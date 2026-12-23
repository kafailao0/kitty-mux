"""Shared terminal I/O, Catppuccin Mocha ANSI palette, Unicode width, and incremental CSI key decoder.

Used by ``kmux.py``, ``hotkeys_panel.py``, and ``copy_mode.py`` (P1-6 / S-2 / S-3):
  - ``RawTerminal``: full raw mode (clears ``ISIG`` so Ctrl+C never kills persistent panels),
    alt screen + hidden cursor, guaranteed restoration on exit.
  - ``WakePipe``: non-blocking self-pipe for waking ``select()`` from signals and worker threads.
  - ``IncrementalKeyDecoder``: stateful byte-stream decoder that handles split ``ESC`` / CSI / SS3 /
    multi-byte UTF-8 sequences across ``os.read()`` boundaries without misclassifying ESC.
  - ``install_panel_signals``: installs ``SIGWINCH``, ``SIGUSR1``, ``SIGTERM``, and ``SIGHUP``
    handlers BEFORE a panel publishes its PID/readiness file.
"""

from __future__ import annotations

from contextlib import suppress
import fcntl
import os
import select
import signal
import sys
import termios
import tty
import unicodedata
from typing import Any, Callable


# --- Catppuccin Mocha ANSI helpers ---

def fg(r: int, g: int, b: int) -> str:
    return f'\033[38;2;{r};{g};{b}m'


def bg(r: int, g: int, b: int) -> str:
    return f'\033[48;2;{r};{g};{b}m'


RST = '\033[0m'
BOLD = '\033[1m'
NOBOLD = '\033[22m'
DIM = '\033[2m'
ITALIC = '\033[3m'
ULINE = '\033[4m'

FG_CRUST = fg(0x11, 0x11, 0x1B)
FG_BASE = fg(0x1E, 0x1E, 0x2E)
FG_SURFACE0 = fg(0x31, 0x32, 0x44)
FG_SURFACE1 = fg(0x45, 0x47, 0x5A)
FG_SURFACE2 = fg(0x58, 0x5B, 0x70)
FG_OVERLAY0 = fg(0x6C, 0x70, 0x86)
FG_OVERLAY1 = fg(0x7F, 0x84, 0x9C)
FG_SUBTEXT0 = fg(0xA6, 0xAD, 0xC8)
FG_SUBTEXT1 = fg(0xBA, 0xC2, 0xDE)
FG_TEXT = fg(0xCD, 0xD6, 0xF4)
FG_BLUE = fg(0x89, 0xB4, 0xFA)
FG_LAVENDER = fg(0xB4, 0xBE, 0xFE)
FG_SAPPHIRE = fg(0x74, 0xC7, 0xEC)
FG_SKY = fg(0x89, 0xDC, 0xEB)
FG_TEAL = fg(0x94, 0xE2, 0xD5)
FG_GREEN = fg(0xA6, 0xE3, 0xA1)
FG_YELLOW = fg(0xF9, 0xE2, 0xAF)
FG_PEACH = fg(0xFA, 0xB3, 0x87)
FG_RED = fg(0xF3, 0x8B, 0xA8)
FG_MAROON = fg(0xEB, 0xA0, 0xAC)
FG_MAUVE = fg(0xCB, 0xA6, 0xF7)
FG_PINK = fg(0xF5, 0xC2, 0xE7)
FG_FLAMINGO = fg(0xF2, 0xCD, 0xCD)
FG_ROSEWATER = fg(0xF5, 0xE0, 0xDC)

BG_NONE = '\033[49m'
BG_CRUST = bg(0x11, 0x11, 0x1B)
BG_BASE = bg(0x1E, 0x1E, 0x2E)
BG_SURFACE0 = bg(0x31, 0x32, 0x44)
BG_SURFACE1 = bg(0x45, 0x47, 0x5A)
BG_SURFACE2 = bg(0x58, 0x5B, 0x70)
BG_BLUE = bg(0x89, 0xB4, 0xFA)
BG_LAVENDER = bg(0xB4, 0xBE, 0xFE)
BG_GREEN = bg(0xA6, 0xE3, 0xA1)
BG_YELLOW = bg(0xF9, 0xE2, 0xAF)
BG_RED = bg(0xF3, 0x8B, 0xA8)
BG_MAUVE = bg(0xCB, 0xA6, 0xF7)
BG_PINK = bg(0xF5, 0xC2, 0xE7)
BG_MAROON = bg(0xEB, 0xA0, 0xAC)
BG_SKY = bg(0x89, 0xDC, 0xEB)
BG_SAPPHIRE = bg(0x74, 0xC7, 0xEC)
BG_TEAL = bg(0x94, 0xE2, 0xD5)
BG_PEACH = bg(0xFA, 0xB3, 0x87)
BG_FLAMINGO = bg(0xF2, 0xCD, 0xCD)
BG_ROSEWATER = bg(0xF5, 0xE0, 0xDC)

NAMED_FG: dict[str, str] = {
    'blue': FG_BLUE,
    'lavender': FG_LAVENDER,
    'sapphire': FG_SAPPHIRE,
    'sky': FG_SKY,
    'teal': FG_TEAL,
    'green': FG_GREEN,
    'yellow': FG_YELLOW,
    'peach': FG_PEACH,
    'red': FG_RED,
    'maroon': FG_MAROON,
    'mauve': FG_MAUVE,
    'pink': FG_PINK,
    'flamingo': FG_FLAMINGO,
    'rosewater': FG_ROSEWATER,
    'text': FG_TEXT,
    'subtext0': FG_SUBTEXT0,
    'subtext1': FG_SUBTEXT1,
    'overlay0': FG_OVERLAY0,
}

NAMED_BG: dict[str, str] = {
    'blue': BG_BLUE,
    'lavender': BG_LAVENDER,
    'sapphire': BG_SAPPHIRE,
    'sky': BG_SKY,
    'green': BG_GREEN,
    'yellow': BG_YELLOW,
    'red': BG_RED,
    'maroon': BG_MAROON,
    'mauve': BG_MAUVE,
    'pink': BG_PINK,
    'flamingo': BG_FLAMINGO,
    'rosewater': BG_ROSEWATER,
    'teal': BG_TEAL,
    'peach': BG_PEACH,
    'surface0': BG_SURFACE0,
    'surface1': BG_SURFACE1,
    'surface2': BG_SURFACE2,
    'base': BG_BASE,
    'crust': BG_CRUST,
}

_THEME_CACHE: list[Any] = []


def sync_theme(mode: str | None = None, *, force: bool = False) -> tuple[str, bool]:
    """Refresh ``FG_*``, ``BG_*``, ``NAMED_FG``, and ``NAMED_BG`` from the active theme."""
    try:
        from . import theme as mux_theme
    except Exception:
        return ('dark', False)
    if mode is not None:
        target = mux_theme.normalize_mode(mode)
        prev = str(_THEME_CACHE[3]) if len(_THEME_CACHE) == 4 else ''
        changed = force or (target != prev)
        if changed:
            _THEME_CACHE[:] = ['', -1, -1, target]
            mux_theme.sync_ansi_globals(globals(), target)
        return (target, changed)
    target, changed = mux_theme.read_theme_mode_cached(_THEME_CACHE)
    if changed or force:
        mux_theme.sync_ansi_globals(globals(), target)
    return (target, changed)


# --- Unicode display width helpers ---

def char_width(ch: str) -> int:
    if not ch:
        return 0
    cp = ord(ch)
    if cp < 0x20 or cp == 0x7F:
        return 0
    if unicodedata.combining(ch):
        return 0
    if unicodedata.east_asian_width(ch) in ('W', 'F'):
        return 2
    return 1


def display_width(text: str) -> int:
    return sum(char_width(ch) for ch in text)


def truncate_display(text: str, max_w: int, ellipsis: str = '…') -> str:
    if max_w <= 0:
        return ''
    if display_width(text) <= max_w:
        return text
    ell_w = display_width(ellipsis)
    if max_w <= ell_w:
        return ellipsis[:max_w]
    budget = max_w - ell_w
    out: list[str] = []
    used = 0
    for ch in text:
        w = char_width(ch)
        if used + w > budget:
            break
        out.append(ch)
        used += w
    return ''.join(out) + ellipsis


def pad_display(text: str, width: int) -> str:
    tr = truncate_display(text, width)
    rem = max(0, width - display_width(tr))
    return tr + (' ' * rem)


# --- Self-pipe wake helper ---

class WakePipe:
    """Non-blocking pipe used to wake a ``select()`` loop from signals or worker threads."""

    def __init__(self) -> None:
        r_fd, w_fd = os.pipe()
        for pfd in (r_fd, w_fd):
            flags = fcntl.fcntl(pfd, fcntl.F_GETFL)
            fcntl.fcntl(pfd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        self.r_fd = r_fd
        self.w_fd = w_fd
        self._closed = False

    def wake(self) -> None:
        if self._closed:
            return
        with suppress(OSError):
            os.write(self.w_fd, b'w')

    def drain(self) -> None:
        if self._closed:
            return
        with suppress(OSError):
            while os.read(self.r_fd, 256):
                pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for pfd in (self.r_fd, self.w_fd):
            with suppress(OSError):
                os.close(pfd)


# --- Raw terminal context manager ---

class RawTerminal:
    """Context manager entering full raw mode (ISIG cleared), alt screen, hidden cursor."""

    def __init__(self, *, fd: int | None = None, alt_screen: bool = True, mouse: bool = False) -> None:
        self.fd = sys.stdin.fileno() if fd is None else fd
        self.alt_screen = alt_screen
        self.mouse = mouse
        self._orig_termios: list[Any] | None = None

    def __enter__(self) -> 'RawTerminal':
        self._orig_termios = termios.tcgetattr(self.fd)
        # Full raw mode clears ISIG so Ctrl+C arrives as '\x03' instead of killing persistent panels!
        tty.setraw(self.fd)
        # Keep OPOST so '\r\n' / '\n' rendering behaves predictably if anything writes '\n'
        attrs = termios.tcgetattr(self.fd)
        attrs[1] |= termios.OPOST
        termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
        seq = b''
        if self.alt_screen:
            seq += b'\033[?1049h\033[?25l'
        if self.mouse:
            seq += b'\033[?1000h\033[?1006h'
        if seq:
            with suppress(OSError):
                os.write(sys.stdout.fileno(), seq)
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        if self._orig_termios is not None:
            with suppress(Exception):
                termios.tcsetattr(self.fd, termios.TCSANOW, self._orig_termios)
        seq = b''
        if self.mouse:
            seq += b'\033[?1006l\033[?1000l'
        if self.alt_screen:
            seq += b'\033[?25h\033[?1049l'
        if seq:
            with suppress(OSError):
                os.write(sys.stdout.fileno(), seq)


# --- Signal installer ---

def install_panel_signals(
    *,
    on_winch: Callable[[int, Any], None] | None = None,
    on_usr1: Callable[[int, Any], None] | None = None,
    on_term: Callable[[int, Any], None] | None = None,
) -> dict[int, Any]:
    """Install SIGWINCH, SIGUSR1, SIGTERM, and SIGHUP BEFORE publishing readiness files (P1-6)."""
    prev: dict[int, Any] = {}
    pairs: list[tuple[int, Callable[[int, Any], None] | None]] = [
        (signal.SIGWINCH, on_winch),
        (signal.SIGUSR1, on_usr1),
        (signal.SIGTERM, on_term),
    ]
    if hasattr(signal, 'SIGHUP'):
        pairs.append((signal.SIGHUP, on_term))
    for sig, handler in pairs:
        if handler is None:
            continue
        with suppress(Exception):
            prev[sig] = signal.signal(sig, handler)
    return prev


def restore_panel_signals(prev: dict[int, Any]) -> None:
    for sig, handler in prev.items():
        with suppress(Exception):
            signal.signal(sig, handler)


# --- Incremental CSI / SS3 / UTF-8 key decoder ---

_CSI_FINAL_MAP: dict[str, str] = {
    'A': 'UP',
    'B': 'DOWN',
    'C': 'RIGHT',
    'D': 'LEFT',
    'H': 'HOME',
    'F': 'END',
    'Z': 'SHIFT_TAB',
}

_CSI_TILDE_MAP: dict[str, str] = {
    '1': 'HOME',
    '3': 'DEL',
    '4': 'END',
    '5': 'PGUP',
    '6': 'PGDN',
    '7': 'HOME',
    '8': 'END',
}


class IncrementalKeyDecoder:
    """Stateful incremental byte-stream key decoder (P1-6).

    Handles split ``ESC``, partial CSI/SS3 sequences (e.g. ``b'\\x1b'`` followed by ``b'[A'``
    in the next ``os.read()``), Kitty CSI u sequences, and split multi-byte UTF-8 characters.
    Call ``feed(chunk)`` for incoming bytes and ``flush_pending_esc()`` when the short
    escape-disambiguation timeout (e.g. 25 ms) expires with no further bytes.
    """

    def __init__(self) -> None:
        self._buf = bytearray()

    @property
    def has_pending_esc(self) -> bool:
        return bool(self._buf) and self._buf[0] == 0x1B

    def flush_pending_esc(self) -> list[str]:
        """Flush a lone buffered ``ESC`` or discard a stale truncated ESC/CSI sequence on timeout."""
        if not self._buf or self._buf[0] != 0x1B:
            return []
        if self._buf == b'\x1b':
            self._buf.clear()
            return ['ESC']
        # Truncated/incomplete ESC sequence (e.g. lone b'\x1b[' or b'\x1bO') timed out -> discard to stop 25ms polling
        self._buf.clear()
        return []

    def feed(self, data: bytes) -> list[str]:
        if data:
            self._buf.extend(data)
        events: list[str] = []
        while self._buf:
            b0 = self._buf[0]
            if b0 == 0x1B:
                if len(self._buf) == 1:
                    # Wait briefly for following '[' / 'O' byte instead of misclassifying as bare ESC
                    break
                b1 = self._buf[1]
                if b1 == ord('['):
                    # CSI sequence: ESC [ <params 0x30-0x3F>* <interm 0x20-0x2F>* <final 0x40-0x7E>
                    idx = 2
                    complete = False
                    while idx < len(self._buf):
                        c = self._buf[idx]
                        if 0x40 <= c <= 0x7E:
                            complete = True
                            break
                        if not (0x20 <= c <= 0x3F):
                            # Malformed CSI: consume ESC and continue
                            del self._buf[:1]
                            events.append('ESC')
                            idx = -1
                            break
                        idx += 1
                    if idx == -1:
                        continue
                    if not complete:
                        if len(self._buf) > 32:
                            del self._buf[:1]
                            events.append('ESC')
                            continue
                        break  # Wait for remaining CSI bytes
                    params = bytes(self._buf[2:idx]).decode('ascii', errors='ignore')
                    final = chr(self._buf[idx])
                    del self._buf[: idx + 1]
                    ev = self._decode_csi(params, final)
                    if ev:
                        events.append(ev)
                    continue
                if b1 == ord('O'):
                    if len(self._buf) < 3:
                        break
                    final = chr(self._buf[2])
                    del self._buf[:3]
                    ev = _CSI_FINAL_MAP.get(final)
                    if ev:
                        events.append(ev)
                    continue
                if b1 == 0x1B:
                    del self._buf[:1]
                    events.append('ESC')
                    continue
                if b1 == 0x0B:  # Alt+Ctrl+k
                    del self._buf[:2]
                    events.append('SCROLL_UP_5')
                    continue
                if b1 == 0x0A:  # Alt+Ctrl+j
                    del self._buf[:2]
                    events.append('SCROLL_DN_5')
                    continue
                if b1 in (0x7F, 0x08):  # Alt+Backspace
                    del self._buf[:2]
                    events.append('ALT_BS')
                    continue
                # Alt+<key> or unknown 2-byte ESC sequence
                del self._buf[:2]
                if 0x20 <= b1 < 0x7F:
                    events.append(f'ALT:{chr(b1)}')
                else:
                    events.append('ESC')
                continue

            if b0 in (0x0D, 0x0A):
                del self._buf[:1]
                events.append('ENTER')
            elif b0 == 0x09:
                del self._buf[:1]
                events.append('TAB')
            elif b0 in (0x7F, 0x08):
                del self._buf[:1]
                events.append('BS')
            elif b0 == 0x01:
                del self._buf[:1]
                events.append('CTRL_A')
            elif b0 == 0x03:
                del self._buf[:1]
                events.append('CTRL_C')
            elif b0 == 0x04:
                del self._buf[:1]
                events.append('CTRL_D')
            elif b0 == 0x05:
                del self._buf[:1]
                events.append('CTRL_E')
            elif b0 == 0x0B:
                del self._buf[:1]
                events.append('CTRL_K')
            elif b0 == 0x13:
                del self._buf[:1]
                events.append('CTRL_S')
            elif b0 == 0x15:
                del self._buf[:1]
                events.append('CTRL_U')
            elif b0 == 0x17:
                del self._buf[:1]
                events.append('CTRL_W')
            elif b0 == 0x10:
                del self._buf[:1]
                events.append('CTRL_P')
            elif b0 == 0x0E:
                del self._buf[:1]
                events.append('CTRL_N')
            elif b0 == 0x06:
                del self._buf[:1]
                events.append('CTRL_F')
            elif b0 == 0x02:
                del self._buf[:1]
                events.append('CTRL_B')
            elif b0 == 0x16:
                del self._buf[:1]
                events.append('CTRL_V')
            elif b0 == 0x1D:
                del self._buf[:1]
                events.append('TOGGLE_HIDE')
            elif b0 == 0x1E:
                del self._buf[:1]
                events.append('TOGGLE_FIND')
            elif b0 < 0x20:
                del self._buf[:1]
            elif b0 < 0x80:
                del self._buf[:1]
                events.append(f'CHAR:{chr(b0)}')
            else:
                # Multi-byte UTF-8 sequence
                if (b0 & 0xE0) == 0xC0:
                    need = 2
                elif (b0 & 0xF0) == 0xE0:
                    need = 3
                elif (b0 & 0xF8) == 0xF0:
                    need = 4
                else:
                    del self._buf[:1]
                    continue
                if len(self._buf) < need:
                    break
                raw_ch = bytes(self._buf[:need])
                del self._buf[:need]
                with suppress(UnicodeDecodeError):
                    ch = raw_ch.decode('utf-8')
                    if ch:
                        events.append(f'CHAR:{ch}')
        return events

    @staticmethod
    def _decode_csi(params: str, final: str) -> str | None:
        if final in ('M', 'm') and params.startswith('<'):
            parts = params[1:].split(';')
            if len(parts) == 3 and all(p.isdigit() for p in parts):
                btn, col, row = int(parts[0]), int(parts[1]), int(parts[2])
                if final == 'M':
                    if (btn & 64) and not (btn & 32):
                        wheel = btn & 3
                        if wheel == 0:
                            return 'MOUSE_WHEEL_UP'
                        if wheel == 1:
                            return 'MOUSE_WHEEL_DOWN'
                        return None
                    if (btn & (32 | 64 | 128)) == 0:
                        return f'MOUSE_PRESS:{btn & 3}:{col}:{row}'
            return None
        if final == 'u':
            if params == '107;7':
                return 'SCROLL_UP_5'
            if params == '106;7':
                return 'SCROLL_DN_5'
            # Kitty keyboard protocol CSI <cp[:shifted]>[;<mod[:event_type]>]u
            parts = params.split(';')
            key_fields = parts[0].split(':')
            head = key_fields[0]
            if not head.isdigit():
                return None
            cp = int(head)
            shifted_cp = int(key_fields[1]) if len(key_fields) > 1 and key_fields[1].isdigit() else None
            mod_mask = 0
            if len(parts) > 1 and parts[1]:
                mod_fields = parts[1].split(':')
                # Ignore key-release events (:3)
                if len(mod_fields) > 1 and mod_fields[1] == '3':
                    return None
                if mod_fields[0].isdigit():
                    mod_mask = max(0, int(mod_fields[0]) - 1)
            shift = bool(mod_mask & 1)
            alt = bool(mod_mask & 2)
            ctrl = bool(mod_mask & 4)
            if cp == 27:
                return 'ESC'
            if cp == 13:
                return 'SHIFT_ENTER' if (shift and not ctrl and not alt) else 'ENTER'
            if cp == 9:
                return 'SHIFT_TAB' if (shift and not ctrl and not alt) else 'TAB'
            if cp in (127, 8):
                return 'ALT_BS' if (alt and not ctrl) else 'BS'
            if cp == 29:
                return 'TOGGLE_HIDE'
            if ctrl and not alt and 32 <= cp < 127:
                low = chr(cp).lower()
                if 'a' <= low <= 'z':
                    return f'CTRL_{low.upper()}'
            if 32 <= cp < 0x110000:
                eff_cp = shifted_cp if (shift and shifted_cp is not None) else cp
                ch = chr(eff_cp)
                if shift and not ctrl and not alt and 'a' <= ch <= 'z':
                    ch = ch.upper()
                if alt and not ctrl and 0x20 <= ord(ch) < 0x7F:
                    return f'ALT:{ch}'
                return f'CHAR:{ch}'
            return None
        if final == '~':
            head = params.split(';', 1)[0]
            return _CSI_TILDE_MAP.get(head)
        return _CSI_FINAL_MAP.get(final)


def read_key_events(
    fd: int,
    decoder: IncrementalKeyDecoder,
    *,
    wake_fd: int | None = None,
    timeout: float | None = None,
) -> tuple[list[str], bool]:
    """Wait on ``fd`` (and optional ``wake_fd``) and return ``(events, woke_from_pipe)``."""
    rlist = [fd] + ([wake_fd] if wake_fd is not None else [])
    eff_timeout = 0.025 if decoder.has_pending_esc else timeout
    if eff_timeout is not None and timeout is not None:
        eff_timeout = min(eff_timeout, timeout)
    try:
        ready, _, _ = select.select(rlist, [], [], eff_timeout)
    except (InterruptedError, OSError):
        return ([], True)
    woke = wake_fd is not None and wake_fd in ready
    events: list[str] = []
    if fd in ready:
        try:
            chunk = os.read(fd, 256)
        except OSError:
            return (['EOF'], woke)
        if not chunk:
            return (['EOF'], woke)
        events.extend(decoder.feed(chunk))
    elif decoder.has_pending_esc:
        events.extend(decoder.flush_pending_esc())
    return (events, woke)
