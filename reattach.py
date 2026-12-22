#!/usr/bin/env python3
"""Catppuccin Mocha 'Taken over / Detached' placeholder screen for a Kitty workspace OS window.

Shown in-place when another client takes over a remote shpool workspace so the
Kitty OS window stays open at its current Space/AeroSpace position:
  - Enter: sends a `reattach` signal over Kitty's local ctl socket so kitty_mux
           claims the workspace back and rebuilds tabs/splits in-place.
  - q / Esc: exits cleanly, closing this placeholder OS window without touching the server.
"""

from __future__ import annotations

from contextlib import suppress
import os
import select
import signal
import sys
import termios
import tty

_PKG_PARENT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if _PKG_PARENT not in sys.path:
    sys.path.insert(0, _PKG_PARENT)

from kitty_mux import ctl_server
from kitty_mux import theme as mux_theme


def _fg(r: int, g: int, b: int) -> str:
    return f'\033[38;2;{r};{g};{b}m'


def _bg(r: int, g: int, b: int) -> str:
    return f'\033[48;2;{r};{g};{b}m'


RST = '\033[0m'
BOLD = '\033[1m'
NOBOLD = '\033[22m'

FG_CRUST = _fg(0x11, 0x11, 0x1B)
FG_SURFACE1 = _fg(0x45, 0x47, 0x5A)
FG_OVERLAY0 = _fg(0x6C, 0x70, 0x86)
FG_SUBTEXT0 = _fg(0xA6, 0xAD, 0xC8)
FG_TEXT = _fg(0xCD, 0xD6, 0xF4)
FG_MAUVE = _fg(0xCB, 0xA6, 0xF7)
FG_YELLOW = _fg(0xF9, 0xE2, 0xAF)
FG_GREEN = _fg(0xA6, 0xE3, 0xA1)
FG_RED = _fg(0xF3, 0x8B, 0xA8)

BG_NONE = '\033[49m'
BG_SURFACE1 = _bg(0x45, 0x47, 0x5A)
BG_MAUVE = _bg(0xCB, 0xA6, 0xF7)
BG_YELLOW = _bg(0xF9, 0xE2, 0xAF)
_THEME_CACHE: list[object] = []


def sync_theme() -> None:
    mode, changed = mux_theme.read_theme_mode_cached(_THEME_CACHE)
    if changed:
        mux_theme.sync_ansi_globals(globals(), mode)

CAP_L = '\ue0b6'
CAP_R = '\ue0b4'
ICON_HOST = '\U000f08c0'


def _pill(text: str, fg: str, bg: str, bg_fg: str, bold: bool = False) -> tuple[str, int]:
    b = BOLD if bold else ''
    return (f'{bg_fg}{BG_NONE}{CAP_L}{fg}{bg}{b}{text}{NOBOLD}{bg_fg}{BG_NONE}{CAP_R}{RST}', len(text) + 2)


def _render(
    host: str,
    ws_name: str,
    owner: str,
    cols: int,
    lines: int,
    status: str = '',
    reason: str = 'taken_over',
) -> str:
    sync_theme()
    card_w = min(62, max(44, cols - 4))
    inner_w = card_w - 4

    def pad_row(content: str, vis_w: int) -> str:
        gap = max(0, inner_w - vis_w)
        return f'{FG_SURFACE1}│{RST} {content}{" " * gap} {FG_SURFACE1}│{RST}'

    is_rebooted = reason == 'rebooted'
    is_local = (host or '').strip().lower() == 'local'
    title_pill, title_w = _pill(f'{ICON_HOST}  {host}:{ws_name}', FG_CRUST, BG_MAUVE, FG_MAUVE, bold=True)
    badge_pill, badge_w = _pill('rebooted' if is_rebooted else 'detached', FG_CRUST, BG_YELLOW, FG_YELLOW, bold=True)
    top_fill = max(1, card_w - title_w - 5)
    top_border = f'{FG_SURFACE1}╭─ {title_pill}{FG_SURFACE1} {"─" * top_fill}╮{RST}'
    bot_border = f'{FG_SURFACE1}╰{"─" * (card_w - 2)}╯{RST}'
    blank = pad_row('', 0)

    msg = (
        ('Host rebooted — local sessions lost' if is_local else 'Host rebooted — remote sessions lost')
        if is_rebooted
        else f'Taken over by {owner}'
    )
    if len(msg) > inner_w:
        msg = msg[: inner_w - 1] + '…'

    k_ent, kw_ent = _pill('Enter', FG_TEXT, BG_SURFACE1, FG_SURFACE1, bold=True)
    k_all, kw_all = _pill('a', FG_TEXT, BG_SURFACE1, FG_SURFACE1, bold=True)
    k_q, kw_q = _pill('q / Esc', FG_TEXT, BG_SURFACE1, FG_SURFACE1, bold=True)
    act1_txt = 'Resurrect workspace (restore tabs & apps)' if is_rebooted else 'Reconnect & pull latest layout'
    act_all_txt = f'Resurrect all workspaces on {host}'
    if len(act_all_txt) > inner_w - kw_all - 2:
        act_all_txt = 'Resurrect all workspaces on host'
    act2_txt = 'Close window (workspace stays saved)' if is_local else 'Close window (workspace stays on server)'
    if len(act2_txt) > inner_w - kw_q - 2:
        act2_txt = 'Close window'

    rows = [
        top_border,
        blank,
        pad_row(f'{badge_pill}  {FG_TEXT}{BOLD}{msg}{RST}', badge_w + 2 + len(msg)),
    ]
    if is_rebooted:
        tip = (
            'Ensure local auth / mounts are ready before resurrecting'
            if is_local
            else 'Ensure remote auth / mounts are ready before resurrecting'
        )
        if len(tip) > inner_w:
            tip = tip[: inner_w - 1] + '…'
        rows.append(pad_row(f'{FG_SUBTEXT0}{tip}{RST}', len(tip)))
    rows.append(blank)
    if status:
        st_txt = status[:inner_w]
        rows.append(pad_row(f'{FG_GREEN}{st_txt}{RST}', len(st_txt)))
        rows.append(blank)
    rows.append(pad_row(f'{k_ent}  {FG_TEXT}{act1_txt}{RST}', kw_ent + 2 + len(act1_txt)))
    if is_rebooted:
        rows.append(pad_row(f'{k_all}  {FG_TEXT}{act_all_txt}{RST}', kw_all + 2 + len(act_all_txt)))
    rows.extend([
        pad_row(f'{k_q}  {FG_SUBTEXT0}{act2_txt}{RST}', kw_q + 2 + len(act2_txt)),
        blank,
        bot_border,
    ])

    left_pad = ' ' * max(0, (cols - card_w) // 2)
    top_pad = max(0, (lines - len(rows)) // 2)
    out = ['\033[?2026h\033[H\033[J']
    if top_pad > 0:
        out.append('\n' * top_pad)
    out.append('\n'.join(f'{left_pad}{r}' for r in rows))
    out.append('\033[?2026l')
    return ''.join(out)


def _parse_args(argv: list[str]) -> tuple[str, str, str, str, str]:
    """Parse named `--host=`/`--ws-id=`/`--ws-name=`/`--owner=`/`--reason=` args (with positional fallback)."""
    host = ''
    ws_id = ''
    ws_name = ''
    owner = ''
    reason = 'taken_over'
    pos: list[str] = []
    i = 0
    n = len(argv)
    while i < n:
        tok = argv[i]
        if tok.startswith('--host='):
            host = tok.split('=', 1)[1]
        elif tok.startswith('--ws-id='):
            ws_id = tok.split('=', 1)[1]
        elif tok.startswith('--ws-name='):
            ws_name = tok.split('=', 1)[1]
        elif tok.startswith('--owner='):
            owner = tok.split('=', 1)[1]
        elif tok.startswith('--reason='):
            reason = tok.split('=', 1)[1]
        elif tok.startswith('--os-wid='):
            pass
        elif tok in ('--host', '--ws-id', '--ws-name', '--owner', '--reason', '--os-wid') and i + 1 < n:
            val = argv[i + 1]
            if tok == '--host':
                host = val
            elif tok == '--ws-id':
                ws_id = val
            elif tok == '--ws-name':
                ws_name = val
            elif tok == '--owner':
                owner = val
            elif tok == '--reason':
                reason = val
            i += 2
            continue
        elif tok == '--':
            pos.extend(argv[i + 1:])
            break
        elif not tok.startswith('-'):
            pos.append(tok)
        i += 1
    if not host and len(pos) > 0:
        host = pos[0]
    if not ws_id and len(pos) > 1:
        ws_id = pos[1]
    if not ws_name and len(pos) > 2:
        ws_name = pos[2]
    if not owner and len(pos) > 3:
        owner = pos[3]
    clean_reason = 'rebooted' if reason == 'rebooted' else 'taken_over'
    return (host or 'remote', ws_id, ws_name or ws_id or 'workspace', owner or 'another client', clean_reason)


def main() -> int:
    host, ws_id, ws_name, owner, reason = _parse_args(sys.argv[1:])

    fd = sys.stdin.fileno()
    orig = termios.tcgetattr(fd)
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)

    def _on_winch(_sig: int, _frame: object) -> None:
        with suppress(OSError):
            os.write(wake_w, b'r')

    signal.signal(signal.SIGWINCH, _on_winch)
    os.write(sys.stdout.fileno(), b'\033[?1049h\033[?25l')
    tty.setcbreak(fd)
    attrs = termios.tcgetattr(fd)
    attrs[3] &= ~termios.ECHO
    termios.tcsetattr(fd, termios.TCSANOW, attrs)

    def _draw_now(msg: str) -> None:
        try:
            sz = os.get_terminal_size()
            cols, lines = sz.columns, sz.lines
        except OSError:
            cols, lines = 80, 24
        frame = _render(host, ws_name, owner, cols, lines, status=msg, reason=reason)
        with suppress(OSError):
            os.write(sys.stdout.fileno(), frame.encode('utf-8'))

    status = ''
    need_render = True
    try:
        while True:
            if need_render:
                _draw_now(status)
                need_render = False

            try:
                r, _, _ = select.select([fd, wake_r], [], [], 1.0)
            except InterruptedError:
                continue
            if wake_r in r:
                with suppress(OSError):
                    while os.read(wake_r, 1024):
                        pass
                need_render = True
            if fd not in r:
                continue
            raw = os.read(fd, 64)
            if not raw:
                return 0
            if raw in (b'\x1b', b'q', b'Q', b'\x03'):
                return 0
            if raw in (b'\r', b'\n', b' '):
                # Draw status BEFORE the blocking ctl signal, and never latch (D-5):
                # Kitty already rejects concurrent attempts with "reattach already in progress".
                verb = 'Resurrecting' if reason == 'rebooted' else 'Reconnecting to'
                status = f'{verb} {host}:{ws_name}…'
                _draw_now(status)
                ok, err = ctl_server.send_local_signal('reattach')
                if not ok:
                    status = f'Reconnect failed: {err or "Kitty unreachable"}'
                    need_render = True
            elif reason == 'rebooted' and raw in (b'a', b'A'):
                status = f'Resurrecting all workspaces on {host}…'
                _draw_now(status)
                ok, err = ctl_server.send_local_signal('reattach_all_host', host)
                if not ok:
                    status = f'Resurrect all failed: {err or "Kitty unreachable"}'
                    need_render = True
    finally:
        with suppress(Exception):
            termios.tcsetattr(fd, termios.TCSANOW, orig)
        with suppress(OSError):
            os.write(sys.stdout.fileno(), b'\033[?25h\033[?1049l')
        for pfd in (wake_r, wake_w):
            with suppress(OSError):
                os.close(pfd)


if __name__ == '__main__':
    raise SystemExit(main())
