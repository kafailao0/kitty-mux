"""Shared pure-stdlib alternate-screen TUI for Kitty-mux SSH reconnect states.

Used by both `ssh.py` (direct SSH + zmx wrapper) and `mux_attach.py` (single-tunnel
multiplexed pane shim, lazy-imported only on disconnect so steady-state startup/RSS
is unaffected). Renders a responsive Catppuccin Mocha card inside the terminal's
alternate screen buffer (`CSI ?1049h` .. `CSI ?1049l`) with synchronized repaints
(`CSI ?2026h` .. `CSI ?2026l`) so reconnect retries and SSH errors never flood or
pollute the main screen scrollback.
"""

from __future__ import annotations

from contextlib import suppress
import fcntl
import os
import re
import select
import struct
import sys
import termios
import unicodedata
from typing import Sequence

# Safe cleanup if SSH drops mid-TUI (nvim, lazygit, etc.): disable mouse/paste/alt-screen/
# kitty-kbd, reset DECSTBM scroll region, show cursor, and reset SGR attributes.
TTY_CLEANUP_SEQ = (
    '\033[?1000l\033[?1002l\033[?1003l\033[?1006l'
    '\033[?2004l\033[?1049l\033[<u\033[r\033[?25h\033[0m'
)
ALT_SCREEN_ENTER = '\033[?1049h\033[?25l'
ALT_SCREEN_LEAVE = '\033[?25h\033[?1049l'


def _fg(r: int, g: int, b: int) -> str:
    return f'\033[38;2;{r};{g};{b}m'


def _bg(r: int, g: int, b: int) -> str:
    return f'\033[48;2;{r};{g};{b}m'


RST = '\033[0m'
BOLD = '\033[1m'
NOBOLD = '\033[22m'

# Catppuccin Mocha palette (matching reattach.py & kmux.py)
FG_CRUST = _fg(0x11, 0x11, 0x1B)
FG_SURFACE1 = _fg(0x45, 0x47, 0x5A)
FG_OVERLAY0 = _fg(0x6C, 0x70, 0x86)
FG_SUBTEXT0 = _fg(0xA6, 0xAD, 0xC8)
FG_TEXT = _fg(0xCD, 0xD6, 0xF4)
FG_LAVENDER = _fg(0xB4, 0xBE, 0xFE)
FG_BLUE = _fg(0x89, 0xB4, 0xFA)
FG_TEAL = _fg(0x94, 0xE2, 0xD5)
FG_GREEN = _fg(0xA6, 0xE3, 0xA1)
FG_YELLOW = _fg(0xF9, 0xE2, 0xAF)
FG_PEACH = _fg(0xFA, 0xB3, 0x87)
FG_RED = _fg(0xF3, 0x8B, 0xA8)

BG_MAUVE = _bg(0xCB, 0xA6, 0xF7)
BG_SURFACE0 = _bg(0x31, 0x32, 0x44)

_ANSI_RE = re.compile(
    r'\x1b(?:\[[0-9;?]*[A-Za-z]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[()][A-Za-z0-9])'
)

_STATE_STYLE: dict[str, tuple[str, str, str]] = {
    'disconnected': ('✖', 'disconnected', FG_RED),
    'error': ('✖', 'error', FG_RED),
    'bridge-down': ('✖', 'bridge-down', FG_RED),
    'reconnecting': ('↻', 'reconnecting', FG_YELLOW),
    'connecting': ('↻', 'connecting', FG_BLUE),
    'waiting': ('↻', 'waiting', FG_TEAL),
    'waking': ('↻', 'waking', FG_YELLOW),
    'paused': ('⏸', 'paused', FG_PEACH),
    'host_rebooted': ('⏸', 'rebooted', FG_YELLOW),
    'session_gone': ('⏸', 'session-gone', FG_YELLOW),
    'ok': ('✓', 'ready', FG_GREEN),
}
_THEME_CACHE: list[Any] = []


def sync_theme(mode: str | None = None, *, force: bool = False) -> bool:
    """Refresh ANSI palette globals when the active theme file changes."""
    try:
        from . import theme as mux_theme
    except Exception:
        return False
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
    mux_theme.sync_ansi_globals(globals(), target)
    _STATE_STYLE.update({
        'disconnected': ('✖', 'disconnected', FG_RED),
        'error': ('✖', 'error', FG_RED),
        'bridge-down': ('✖', 'bridge-down', FG_RED),
        'reconnecting': ('↻', 'reconnecting', FG_YELLOW),
        'connecting': ('↻', 'connecting', FG_BLUE),
        'waiting': ('↻', 'waiting', FG_TEAL),
        'waking': ('↻', 'waking', FG_YELLOW),
        'paused': ('⏸', 'paused', FG_PEACH),
        'host_rebooted': ('⏸', 'rebooted', FG_YELLOW),
        'session_gone': ('⏸', 'session-gone', FG_YELLOW),
        'ok': ('✓', 'ready', FG_GREEN),
    })
    return True


def sanitize_text(text: str) -> str:
    """Strip ANSI escapes and control chars, collapsing whitespace to single spaces."""
    if not text:
        return ''
    stripped = _ANSI_RE.sub('', text)
    cleaned = ''.join(ch if (ord(ch) >= 0x20 and ch != '\x7f') else ' ' for ch in stripped)
    return ' '.join(cleaned.split())


def char_width(ch: str) -> int:
    """Approximate terminal display column width of a single Unicode code point."""
    cp = ord(ch)
    if cp < 0x20 or cp == 0x7F:
        return 0
    cat = unicodedata.category(ch)
    if cat in ('Mn', 'Me', 'Cf'):
        return 0
    if unicodedata.east_asian_width(ch) in ('W', 'F'):
        return 2
    return 1


def display_width(text: str) -> int:
    """Return terminal display column width of `text` (ignoring ANSI escapes)."""
    plain = _ANSI_RE.sub('', text)
    return sum(char_width(ch) for ch in plain)


def truncate_width(text: str, max_w: int) -> str:
    """Truncate sanitized `text` strictly so `display_width(result) <= max_w`."""
    if max_w <= 0:
        return ''
    clean = sanitize_text(text)
    if display_width(clean) <= max_w:
        return clean
    if max_w == 1:
        return '…'
    out: list[str] = []
    used = 0
    limit = max_w - 1
    for ch in clean:
        cw = char_width(ch)
        if used + cw > limit:
            break
        out.append(ch)
        used += cw
    return ''.join(out).rstrip() + '…'


def wrap_width(text: str, max_w: int, max_lines: int = 3) -> list[str]:
    """Word-wrap sanitized `text` into at most `max_lines` lines fitting within `max_w`."""
    clean = sanitize_text(text)
    if not clean or max_w <= 0 or max_lines <= 0:
        return []
    words = clean.split(' ')
    lines: list[str] = []
    cur = ''
    cur_w = 0
    idx = 0
    n = len(words)
    while idx < n and len(lines) < max_lines:
        w = words[idx]
        ww = display_width(w)
        if not cur:
            if ww <= max_w:
                cur = w
                cur_w = ww
                idx += 1
            else:
                # Hard-split overly long token across lines
                if len(lines) == max_lines - 1:
                    lines.append(truncate_width(w, max_w))
                    idx += 1
                    break
                piece: list[str] = []
                pw = 0
                split_at = 0
                for j, ch in enumerate(w):
                    cw = char_width(ch)
                    if pw + cw > max_w:
                        break
                    piece.append(ch)
                    pw += cw
                    split_at = j + 1
                if split_at <= 0:
                    split_at = 1
                    piece = [w[0]]
                lines.append(''.join(piece))
                words[idx] = w[split_at:]
        elif cur_w + 1 + ww <= max_w:
            cur = f'{cur} {w}'
            cur_w += 1 + ww
            idx += 1
        else:
            if len(lines) == max_lines - 1:
                rest = f'{cur} ' + ' '.join(words[idx:])
                lines.append(truncate_width(rest, max_w))
                cur = ''
                idx = n
                break
            lines.append(cur)
            cur = ''
            cur_w = 0
    if cur and len(lines) < max_lines:
        if idx < n:
            rest = f'{cur} ' + ' '.join(words[idx:])
            lines.append(truncate_width(rest, max_w))
        else:
            lines.append(cur)
    return lines


def get_term_size(fd: int | None = None) -> tuple[int, int]:
    """Return `(cols, rows)` for `fd` (default stdout), falling back to `(80, 24)`."""
    target_fd = sys.stdout.fileno() if fd is None else fd
    try:
        packed = fcntl.ioctl(target_fd, termios.TIOCGWINSZ, b'\x00' * 8)
        rows, cols, _, _ = struct.unpack('HHHH', packed)
        if cols > 0 and rows > 0:
            return (int(cols), int(rows))
    except (OSError, ValueError):
        pass
    try:
        sz = os.get_terminal_size(target_fd)
        if sz.columns > 0 and sz.lines > 0:
            return (int(sz.columns), int(sz.lines))
    except OSError:
        pass
    return (80, 24)


def write_all_fd(fd: int, data: bytes) -> bool:
    """Write all `data` bytes to `fd`, handling EINTR and EAGAIN cleanly."""
    mv = memoryview(data)
    written = 0
    total = len(data)
    while written < total:
        try:
            n = os.write(fd, mv[written:])
            if n <= 0:
                return False
            written += n
        except BlockingIOError:
            with suppress(OSError):
                select.select([], [fd], [], 0.05)
        except InterruptedError:
            continue
        except OSError:
            return False
    return True


def _format_action_rows(
    actions: Sequence[tuple[str, str]],
    inner_w: int,
    max_rows: int = 2,
) -> list[tuple[str, int]]:
    """Pack `(key, label)` hints into 1-2 styled rows fitting strictly inside `inner_w`."""
    if not actions or inner_w <= 4 or max_rows <= 0:
        return []
    rendered_items: list[tuple[str, int]] = []
    for key, label in actions:
        k = sanitize_text(key)
        lbl = sanitize_text(label)
        if not k and not lbl:
            continue
        plain = f'[{k}] {lbl}' if lbl else f'[{k}]'
        w = display_width(plain)
        if w > inner_w:
            clipped = truncate_width(plain, inner_w)
            rendered_items.append((f'{FG_SUBTEXT0}{clipped}{RST}', display_width(clipped)))
        else:
            ansi = (
                f'{BG_SURFACE0}{FG_LAVENDER}{BOLD}[{k}]{RST}'
                f'{f" {FG_SUBTEXT0}{lbl}{RST}" if lbl else ""}'
            )
            rendered_items.append((ansi, w))

    rows: list[tuple[str, int]] = []
    cur_parts: list[str] = []
    cur_w = 0
    sep_ansi = f'  {FG_SURFACE1}·{RST}  '
    sep_w = 5
    tight_sep_ansi = '  '
    tight_sep_w = 2

    for ansi, w in rendered_items:
        if not cur_parts:
            cur_parts.append(ansi)
            cur_w = w
            continue
        if cur_w + sep_w + w <= inner_w:
            cur_parts.append(sep_ansi + ansi)
            cur_w += sep_w + w
        elif cur_w + tight_sep_w + w <= inner_w:
            cur_parts.append(tight_sep_ansi + ansi)
            cur_w += tight_sep_w + w
        else:
            rows.append((''.join(cur_parts), cur_w))
            if len(rows) >= max_rows:
                return rows
            cur_parts = [ansi]
            cur_w = w
    if cur_parts and len(rows) < max_rows:
        rows.append((''.join(cur_parts), cur_w))
    return rows


def render_reconnect_screen(
    host: str,
    session: str,
    state: str,
    cols: int,
    rows: int,
    *,
    headline: str = '',
    detail: str = '',
    meta: str = '',
    actions: Sequence[tuple[str, str]] = (),
    footer_cursor_below: bool = False,
) -> str:
    """Render a full synchronized alt-screen frame that never wraps or scrolls."""
    sync_theme()
    eff_cols = max(16, int(cols))
    eff_rows = max(2, int(rows))
    clean_host = sanitize_text(host) or 'remote'
    clean_sess = sanitize_text(session) or 'auto'
    clean_headline = sanitize_text(headline)
    clean_detail = sanitize_text(detail)
    clean_meta = sanitize_text(meta)

    icon, state_label, accent_fg = _STATE_STYLE.get(
        state,
        ('↻', sanitize_text(state) or 'reconnecting', FG_YELLOW),
    )

    # Compact layout for narrow or very short split panes (strictly <= eff_cols - 1 & <= eff_rows)
    if eff_cols < 44 or eff_rows < 9:
        max_w = max(12, eff_cols - 1)
        out_lines: list[str] = []

        hdr_prefix = f'{icon} kmux [{state_label}] '
        hdr_target = f'{clean_host} ({clean_sess})'
        hdr_plain = truncate_width(hdr_prefix + hdr_target, max_w)
        if hdr_plain.startswith(hdr_prefix):
            rest_hdr = hdr_plain[len(hdr_prefix) :]
            out_lines.append(
                f'{accent_fg}{BOLD}{icon} kmux [{state_label}]{RST} {FG_TEXT}{rest_hdr}{RST}'
            )
        else:
            out_lines.append(f'{accent_fg}{BOLD}{hdr_plain}{RST}')

        if clean_headline and len(out_lines) < eff_rows:
            hl = truncate_width(f'  {clean_headline}', max_w)
            out_lines.append(f'{FG_TEXT}{hl}{RST}')

        if clean_detail and len(out_lines) < eff_rows - (1 if actions and eff_rows >= 3 else 0):
            det_budget = max(1, eff_rows - len(out_lines) - (1 if actions and eff_rows >= 4 else 0))
            det_lines = wrap_width(clean_detail, max(6, max_w - 4), max_lines=min(2, det_budget))
            for i, dl in enumerate(det_lines):
                if len(out_lines) >= eff_rows:
                    break
                mark = f'{accent_fg}▸{RST} ' if i == 0 else '  '
                out_lines.append(f'  {mark}{FG_SUBTEXT0}{dl}{RST}')

        if actions and len(out_lines) < eff_rows:
            act_plain = '  ' + ' · '.join(
                f'[{sanitize_text(k)}] {sanitize_text(lbl)}' if lbl else f'[{sanitize_text(k)}]'
                for k, lbl in actions
            )
            act_clipped = truncate_width(act_plain, max_w)
            out_lines.append(f'{FG_OVERLAY0}{act_clipped}{RST}')

        body = '\r\n'.join(out_lines[:eff_rows])
        return f'\033[?2026h\033[H\033[J{body}\033[?2026l'

    # Full Catppuccin Mocha rounded card centered inside alt screen
    card_w = min(68, eff_cols - 4)
    inner_w = card_w - 4

    def pad_row(content: str, vis_w: int) -> str:
        gap = max(0, inner_w - vis_w)
        return f'{FG_SURFACE1}│{RST} {content}{" " * gap} {FG_SURFACE1}│{RST}'

    title_raw = f'{clean_host}:{clean_sess}'
    title_txt = truncate_width(title_raw, max(8, card_w - 8))
    hdr_plain = f' {title_txt} '
    hdr_w = display_width(hdr_plain)
    top_fill = max(1, card_w - 3 - hdr_w)
    top_border = (
        f'{FG_SURFACE1}╭─{FG_CRUST}{BG_MAUVE}{BOLD}{hdr_plain}{RST}'
        f'{FG_SURFACE1}{"─" * top_fill}╮{RST}'
    )
    bot_border = f'{FG_SURFACE1}╰{"─" * (card_w - 2)}╯{RST}'
    blank = pad_row('', 0)

    badge_plain = f'{icon} kmux [{state_label}]'
    badge_w = display_width(badge_plain)
    if clean_headline and badge_w + 2 < inner_w:
        hl_txt = truncate_width(clean_headline, inner_w - badge_w - 2)
        status_row = pad_row(
            f'{accent_fg}{BOLD}{badge_plain}{RST}  {FG_TEXT}{hl_txt}{RST}',
            badge_w + 2 + display_width(hl_txt),
        )
    else:
        shown_badge = truncate_width(badge_plain, inner_w)
        status_row = pad_row(
            f'{accent_fg}{BOLD}{shown_badge}{RST}',
            display_width(shown_badge),
        )

    meta_row: str | None = None
    if clean_meta:
        m_txt = truncate_width(clean_meta, inner_w)
        meta_row = pad_row(f'{FG_OVERLAY0}{m_txt}{RST}', display_width(m_txt))

    # Budget lines dynamically so total card height ALWAYS fits inside eff_rows
    action_rows = _format_action_rows(actions, inner_w, max_rows=2 if eff_rows >= 12 else 1)
    # Fixed rows: top + bot + status + optional meta + actions
    fixed_count = 3 + (1 if meta_row else 0) + len(action_rows)
    avail_extra = max(0, eff_rows - fixed_count)

    # Allocate error lines and breathable vertical spacing cleanly
    max_err_lines = 0
    if clean_detail and avail_extra >= 1:
        # Leave room for separators when screen is tall
        if avail_extra >= 6:
            max_err_lines = 3
        elif avail_extra >= 4:
            max_err_lines = 2
        else:
            max_err_lines = 1
    detail_lines = (
        wrap_width(clean_detail, max(8, inner_w - 2), max_lines=max_err_lines)
        if max_err_lines > 0
        else []
    )
    detail_rows = [
        pad_row(
            f'{accent_fg}▸{RST} {FG_SUBTEXT0}{ln}{RST}' if i == 0 else f'  {FG_SUBTEXT0}{ln}{RST}',
            2 + display_width(ln),
        )
        for i, ln in enumerate(detail_lines)
    ]

    # Assemble card with breathing room only if it fits within eff_rows
    def _assemble(spacers: tuple[bool, bool, bool, bool]) -> list[str]:
        sp_top, sp_mid1, sp_mid2, sp_bot = spacers
        out: list[str] = [top_border]
        if sp_top:
            out.append(blank)
        out.append(status_row)
        if meta_row is not None:
            out.append(meta_row)
        if detail_rows:
            if sp_mid1:
                out.append(blank)
            out.extend(detail_rows)
        if action_rows:
            if sp_mid2:
                out.append(blank)
            for a_ansi, a_w in action_rows:
                out.append(pad_row(a_ansi, a_w))
        if sp_bot:
            out.append(blank)
        out.append(bot_border)
        return out

    card_rows: list[str] = []
    for sp_cfg in (
        (True, True, True, True),
        (True, False, True, True),
        (False, False, True, False),
        (False, False, False, False),
    ):
        cand = _assemble(sp_cfg)
        if len(cand) <= eff_rows:
            card_rows = cand
            break
    if not card_rows:
        card_rows = _assemble((False, False, False, False))[:eff_rows]

    left_pad = ' ' * max(0, (eff_cols - card_w) // 2)
    top_pad = max(0, (eff_rows - len(card_rows)) // 2)
    parts = ['\033[?2026h\033[H\033[J']
    if top_pad > 0:
        parts.append('\r\n' * top_pad)
    parts.append('\r\n'.join(f'{left_pad}{r}' for r in card_rows))
    if footer_cursor_below:
        foot_row = top_pad + len(card_rows) + 2
        if foot_row <= eff_rows:
            parts.append(f'\033[{foot_row};1H')
    parts.append('\033[?2026l')
    return ''.join(parts)


class AltScreenUI:
    """Manages an alternate-screen TUI lifecycle for a single pane process."""

    def __init__(self, stdout_fd: int | None = None, *, enabled: bool = True) -> None:
        self._fd = sys.stdout.fileno() if stdout_fd is None else int(stdout_fd)
        self.enabled = bool(enabled)
        self.active = False
        self._last_frame: bytes | None = None
        self._last_size: tuple[int, int] | None = None
        self._last_kwargs: dict[str, object] | None = None

    def enter(self, *, include_cleanup: bool = True) -> None:
        if not self.enabled or self.active:
            return
        seq = (TTY_CLEANUP_SEQ if include_cleanup else '') + ALT_SCREEN_ENTER
        write_all_fd(self._fd, seq.encode('utf-8'))
        self.active = True
        self._last_frame = None
        self._last_size = None

    def render(
        self,
        host: str,
        session: str,
        state: str,
        *,
        headline: str = '',
        detail: str = '',
        meta: str = '',
        actions: Sequence[tuple[str, str]] = (),
        footer_cursor_below: bool = False,
        force: bool = False,
    ) -> None:
        if not self.enabled:
            return
        self._last_kwargs = {
            'host': host,
            'session': session,
            'state': state,
            'headline': headline,
            'detail': detail,
            'meta': meta,
            'actions': tuple(actions),
            'footer_cursor_below': footer_cursor_below,
        }
        was_active = self.active
        if not was_active:
            self.enter(include_cleanup=True)
        cols, rows = get_term_size(self._fd)
        frame = render_reconnect_screen(
            host,
            session,
            state,
            cols,
            rows,
            headline=headline,
            detail=detail,
            meta=meta,
            actions=actions,
            footer_cursor_below=footer_cursor_below,
        ).encode('utf-8')
        if not force and was_active and self._last_frame == frame and self._last_size == (cols, rows):
            return
        write_all_fd(self._fd, frame)
        self._last_frame = frame
        self._last_size = (cols, rows)

    def redraw(self) -> None:
        """Re-render the most recent state (e.g. after SIGWINCH)."""
        if not self.enabled or not self.active or self._last_kwargs is None:
            return
        kw = self._last_kwargs
        self.render(
            str(kw['host']),
            str(kw['session']),
            str(kw['state']),
            headline=str(kw['headline']),
            detail=str(kw['detail']),
            meta=str(kw['meta']),
            actions=kw['actions'],  # type: ignore[arg-type]
            footer_cursor_below=bool(kw['footer_cursor_below']),
            force=True,
        )

    def leave(self, *, emit_cleanup: bool = False) -> None:
        if not self.active:
            return
        seq = ALT_SCREEN_LEAVE + (TTY_CLEANUP_SEQ if emit_cleanup else '')
        write_all_fd(self._fd, seq.encode('utf-8'))
        self.active = False
        self._last_frame = None
        self._last_size = None
