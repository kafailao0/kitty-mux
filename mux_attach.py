#!/usr/bin/env python3
"""Ultra-thin stdlib-only Kitty pane shim for kitty-mux single-tunnel transport.

Designed to stay minimal (~5-7 MB RSS, ~30 ms startup on macOS Apple-signed python3)
by importing ONLY stdlib + `mux_proto` directly (bypassing `kitty_mux/__init__.py`).

Accepts the exact same CLI flags as `kitty_mux/ssh.py`, connects to `mux_bridge.py`
(auto-starting it if needed), and falls back cleanly via `os.execv` to `ssh.py` if the
bridge or remote `kmux-relay` binary is unavailable.
"""

from __future__ import annotations

import fcntl
import json
import os
import select
import signal
import socket
import struct
import sys
import termios
import time
import tty

_PKG_DIR = os.path.dirname(os.path.realpath(__file__))
if _PKG_DIR not in sys.path:
    sys.path.insert(0, _PKG_DIR)

import mux_proto  # noqa: E402


def _parse_cli(argv: list[str]) -> dict[str, object]:
    out: dict[str, object] = {
        'host': '',
        'session': '',
        'ws_id': '',
        'client_id': '',
        'dir': '',
        'exec_cmd': '',
        'resurrect_cmd': '',
        'prefill_cmd': '',
        'connect_timeout': 10,
        'auto': False,
        'once': False,
        'bridge_sock': mux_proto.default_bridge_sock_path(),
        'no_autostart': False,
        'no_fallback': False,
    }
    i = 0
    n = len(argv)
    after_dd = False
    while i < n:
        tok = argv[i]
        if not after_dd and tok == '--':
            after_dd = True
            i += 1
            continue
        if after_dd:
            if not out['host']:
                out['host'] = tok
            i += 1
            continue
        if tok == '--auto':
            out['auto'] = True
            i += 1
            continue
        if tok in ('-1', '--once'):
            out['once'] = True
            i += 1
            continue
        if tok == '--no-autostart':
            out['no_autostart'] = True
            i += 1
            continue
        if tok == '--no-fallback':
            out['no_fallback'] = True
            i += 1
            continue
        if tok == '--no-auto-wake':
            i += 1
            continue
        if tok.startswith('--') and '=' in tok:
            k, v = tok.split('=', 1)
            if k == '--session':
                out['session'] = v
            elif k == '--ws-id':
                out['ws_id'] = v
            elif k == '--client-id':
                out['client_id'] = v
            elif k == '--dir':
                out['dir'] = v
            elif k == '--exec-cmd':
                out['exec_cmd'] = v
            elif k == '--resurrect-cmd':
                out['resurrect_cmd'] = v
            elif k == '--prefill-cmd':
                out['prefill_cmd'] = v
            elif k == '--connect-timeout':
                try:
                    out['connect_timeout'] = int(v)
                except ValueError:
                    pass
            elif k == '--bridge-sock':
                out['bridge_sock'] = os.path.expanduser(v)
            i += 1
            continue
        if tok in ('-s', '--session', '--ws-id', '--client-id', '-d', '--dir',
                   '--exec-cmd', '--resurrect-cmd', '--prefill-cmd',
                   '--connect-timeout', '--bridge-sock') and i + 1 < n:
            v = argv[i + 1]
            if tok in ('-s', '--session'):
                out['session'] = v
            elif tok == '--ws-id':
                out['ws_id'] = v
            elif tok == '--client-id':
                out['client_id'] = v
            elif tok in ('-d', '--dir'):
                out['dir'] = v
            elif tok == '--exec-cmd':
                out['exec_cmd'] = v
            elif tok == '--resurrect-cmd':
                out['resurrect_cmd'] = v
            elif tok == '--prefill-cmd':
                out['prefill_cmd'] = v
            elif tok == '--connect-timeout':
                try:
                    out['connect_timeout'] = int(v)
                except ValueError:
                    pass
            elif tok == '--bridge-sock':
                out['bridge_sock'] = os.path.expanduser(v)
            i += 2
            continue
        if not tok.startswith('-') and not out['host']:
            out['host'] = tok
        i += 1
    return out


def _get_term_size(fd: int) -> tuple[int, int]:
    try:
        packed = fcntl.ioctl(fd, termios.TIOCGWINSZ, b'\x00' * 8)
        rows, cols, _, _ = struct.unpack('HHHH', packed)
        if cols > 0 and rows > 0:
            return (cols, rows)
    except OSError:
        pass
    return (80, 24)


def _write_all_fd(fd: int, data: bytes) -> bool:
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
            select.select([], [fd], [], 0.05)
        except InterruptedError:
            continue
        except OSError:
            return False
    return True


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _kitty_pid_str() -> str:
    kpid = (os.environ.get('KITTY_PID') or '').strip()
    if kpid.isdigit():
        return kpid
    listen_on = os.environ.get('KITTY_LISTEN_ON', '')
    tail = listen_on.rsplit('-', 1)[-1] if '-' in listen_on else ''
    return tail if tail.isdigit() else ''


def _notify_kitty_local_signal(kind: str, payload: str = '') -> bool:
    """Best-effort local ctl signal to Kitty (`pane_attach`, `host_rebooted`, etc.)."""
    raw_wid = (os.environ.get('KITTY_WINDOW_ID') or '').strip()
    kpid = _kitty_pid_str()
    if not raw_wid.isdigit() or not kpid.isdigit():
        return False
    xdg = (os.environ.get('XDG_STATE_HOME') or '').strip()
    state_dir = os.path.join(os.path.expanduser(xdg) if xdg else os.path.expanduser('~/.local/state'), 'kitty')
    sock_path = os.path.join(state_dir, f'kmux-ctl-{kpid}-local.sock')
    if not os.path.exists(sock_path):
        return False
    req = (json.dumps({
        'op': 'signal',
        'window_id': int(raw_wid),
        'kind': kind,
        'payload': payload,
    }, separators=(',', ':')) + '\n').encode('utf-8')
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(0.35)
    try:
        s.connect(sock_path)
        s.sendall(req)
        resp = s.recv(512)
        return b'"ok":true' in resp or b'"ok": true' in resp
    except OSError:
        return False
    finally:
        s.close()


def _notify_kitty_pane_attach() -> None:
    """Best-effort `pane_attach` signal to Kitty's local ctl socket (suppresses replayed alerts for 8s)."""
    _notify_kitty_local_signal('pane_attach', '')


def _resolve_local_ctl_sock(host: str) -> str:
    xdg = (os.environ.get('XDG_STATE_HOME') or '').strip()
    state_dir = os.path.join(os.path.expanduser(xdg) if xdg else os.path.expanduser('~/.local/state'), 'kitty')
    clean_h = ''.join(c if (c.isalnum() or c in '._-') else '_' for c in host) or 'host'
    kpid = _kitty_pid_str()
    if kpid.isdigit():
        cand = os.path.join(state_dir, f'kmux-ctl-{kpid}-{clean_h}.sock')
        if os.path.exists(cand):
            return cand
    try:
        prefix = 'kmux-ctl-'
        suffix = f'-{clean_h}.sock'
        best = ''
        best_mt = -1.0
        for name in os.listdir(state_dir):
            if name.startswith(prefix) and name.endswith(suffix):
                mid = name[len(prefix) : -len(suffix)]
                if mid.isdigit() and not _pid_alive(int(mid)):
                    continue
                p = os.path.join(state_dir, name)
                mt = os.path.getmtime(p)
                if mt > best_mt:
                    best_mt = mt
                    best = p
        return best
    except OSError:
        return ''


def _exec_ssh_py_fallback(raw_argv: list[str]) -> None:
    ssh_py = os.path.join(_PKG_DIR, 'ssh.py')
    if not os.path.isfile(ssh_py):
        sys.exit(127)
    clean_args: list[str] = []
    i = 0
    while i < len(raw_argv):
        a = raw_argv[i]
        if a in ('--no-autostart', '--no-fallback') or a.startswith('--bridge-sock='):
            i += 1
            continue
        if a == '--bridge-sock':
            i += 2
            continue
        clean_args.append(a)
        i += 1
    os.execv(sys.executable, [sys.executable, ssh_py, *clean_args])


def _spawn_bridge(sock_path: str) -> None:
    parent = os.path.dirname(sock_path)
    if parent:
        os.makedirs(parent, mode=0o700, exist_ok=True)
    bridge_py = os.path.join(_PKG_DIR, 'mux_bridge.py')
    log_path = sock_path + '.log'
    # Double-fork so mux_bridge.py is reparented to PID 1 and never leaves a zombie under mux_attach.py
    pid = os.fork()
    if pid == 0:
        try:
            os.setsid()
            pid2 = os.fork()
            if pid2 > 0:
                os._exit(0)
            devnull = os.open(os.devnull, os.O_RDONLY)
            logfd = os.open(log_path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
            os.dup2(devnull, 0)
            os.dup2(logfd, 1)
            os.dup2(logfd, 2)
            if devnull > 2:
                os.close(devnull)
            if logfd > 2:
                os.close(logfd)
            os.execv(sys.executable, [sys.executable, bridge_py, 'run', '--sock', sock_path])
        except BaseException:
            os._exit(127)
    try:
        os.waitpid(pid, 0)
    except OSError:
        pass


def _connect_or_start_bridge(sock_path: str, allow_autostart: bool) -> socket.socket:
    def _try_connect() -> socket.socket:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.connect(sock_path)
            return s
        except OSError:
            s.close()
            raise

    try:
        return _try_connect()
    except OSError:
        if not allow_autostart:
            raise
    _spawn_bridge(sock_path)
    deadline = time.monotonic() + 3.0
    while True:
        try:
            return _try_connect()
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.015)


def _truncate_text(text: str, max_len: int) -> str:
    if max_len <= 0:
        return ''
    if len(text) <= max_len:
        return text
    if max_len == 1:
        return '…'
    return text[: max_len - 1] + '…'


def _format_banner_bytes(
    host: str,
    session: str,
    state: str,
    detail: str,
    cols: int,
    *,
    in_place: bool,
    include_cleanup: bool,
) -> bytes:
    """Format a compact 2-line status banner guaranteed not to wrap or scroll on updates."""
    max_w = max(20, int(cols) - 1)
    lbl = session or 'auto'
    clean_det = ' '.join((detail or '').split())

    if state in ('paused', 'host_rebooted', 'session_gone'):
        icon = '⏸'
        icon_col = '\x1b[38;2;249;226;175m'
    elif state in ('error', 'bridge-down'):
        icon = '✖'
        icon_col = '\x1b[38;2;243;139;168m'
    else:
        icon = '↻'
        icon_col = '\x1b[38;2;249;226;175m'

    state_label = {'host_rebooted': 'rebooted', 'session_gone': 'session-gone'}.get(state, state)
    prefix_plain = f'{icon} kmux [{state_label}] {host} ({lbl})'
    tail_plain = f': {clean_det}' if clean_det else ''
    if len(prefix_plain) >= max_w:
        line1_text = _truncate_text(prefix_plain, max_w)
        line1 = f'{icon_col}{line1_text[:1]}\x1b[0m\x1b[38;2;166;173;200m{line1_text[1:]}\x1b[0m'
    else:
        avail_tail = max_w - len(prefix_plain)
        shown_tail = _truncate_text(tail_plain, avail_tail) if tail_plain else ''
        line1 = (
            f'{icon_col}{icon}\x1b[0m '
            f'\x1b[38;2;166;173;200mkmux [{state_label}] '
            f'\x1b[38;2;205;214;244m{host}'
            f'\x1b[38;2;108;112;134m ({lbl}){shown_tail}\x1b[0m'
        )

    if state == 'host_rebooted':
        hint_plain = '  [Enter] resurrect · [n] new shell · [q] close'
        hint_ansi = (
            '  \x1b[38;2;180;190;254m[Enter]\x1b[38;2;108;112;134m resurrect · '
            '\x1b[38;2;180;190;254m[n]\x1b[38;2;108;112;134m new shell · '
            '\x1b[38;2;180;190;254m[q]\x1b[38;2;108;112;134m close\x1b[0m'
        )
    elif state == 'session_gone':
        hint_plain = '  [Enter] new shell · [q] close'
        hint_ansi = (
            '  \x1b[38;2;180;190;254m[Enter]\x1b[38;2;108;112;134m new shell · '
            '\x1b[38;2;180;190;254m[q]\x1b[38;2;108;112;134m close\x1b[0m'
        )
    else:
        hint_plain = '  [Enter] retry · [r] reset · [q] close'
        hint_ansi = (
            '  \x1b[38;2;180;190;254m[Enter]\x1b[38;2;108;112;134m retry · '
            '\x1b[38;2;180;190;254m[r]\x1b[38;2;108;112;134m reset · '
            '\x1b[38;2;180;190;254m[q]\x1b[38;2;108;112;134m close\x1b[0m'
        )
    if len(hint_plain) <= max_w:
        line2 = hint_ansi
    else:
        line2 = f'\x1b[38;2;108;112;134m{_truncate_text(hint_plain, max_w)}\x1b[0m'

    parts: list[bytes] = []
    if include_cleanup and not in_place:
        parts.append(mux_proto.TTY_CLEANUP_SEQ)
    if in_place:
        # Overwrite the exact 2 lines previously drawn (cursor sits on line 2).
        parts.append(f'\x1b[1A\r\x1b[K{line1}\r\n\x1b[K{line2}'.encode('utf-8'))
    else:
        parts.append(f'\r\n\x1b[K{line1}\r\n\x1b[K{line2}'.encode('utf-8'))
    return b''.join(parts)


def _clear_banner_in_place(stdout_fd: int) -> None:
    _write_all_fd(stdout_fd, b'\r\x1b[K\x1b[1A\r\x1b[K')


def _write_banner(
    stdout_fd: int,
    host: str,
    session: str,
    state: str,
    detail: str,
    *,
    in_place: bool = False,
) -> None:
    cols, _ = _get_term_size(stdout_fd)
    data = _format_banner_bytes(
        host,
        session,
        state,
        detail,
        cols,
        in_place=in_place,
        include_cleanup=not in_place,
    )
    _write_all_fd(stdout_fd, data)


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    opts = _parse_cli(raw_argv)
    host = str(opts['host'] or '').strip()
    if not host:
        sys.stderr.write('mux_attach.py: missing host argument\n')
        return 2
    if host == 'local':
        _exec_ssh_py_fallback(raw_argv)
    if not mux_proto.is_valid_host(host):
        sys.stderr.write(f'mux_attach.py: invalid host {host!r}\n')
        return 2
    session = str(opts['session'] or '')
    if session and not mux_proto.is_valid_session_name(session):
        sys.stderr.write(f'mux_attach.py: invalid session {session!r}\n')
        return 2
    ws_id = str(opts['ws_id'] or '')
    if ws_id and not mux_proto.is_valid_ws_id(ws_id):
        sys.stderr.write(f'mux_attach.py: invalid ws_id {ws_id!r}\n')
        return 2

    sock_path = str(opts['bridge_sock'])
    allow_autostart = not bool(opts['no_autostart'])
    allow_fallback = not bool(opts['no_fallback'])
    once = bool(opts['once'])

    try:
        sock = _connect_or_start_bridge(sock_path, allow_autostart)
    except OSError as exc:
        if allow_fallback:
            _exec_ssh_py_fallback(raw_argv)
        sys.stderr.write(f'mux_attach.py: bridge unavailable: {exc}\n')
        return 255

    # Signal self-pipe for SIGWINCH / SIGUSR2 / SIGTERM / SIGHUP
    sig_r, sig_w = os.pipe()
    for pfd in (sig_r, sig_w):
        fl = fcntl.fcntl(pfd, fcntl.F_GETFL)
        fcntl.fcntl(pfd, fcntl.F_SETFL, fl | os.O_NONBLOCK)

    def _sig_write(ch: bytes) -> None:
        try:
            os.write(sig_w, ch)
        except OSError:
            pass

    signal.signal(signal.SIGWINCH, lambda _s, _f: _sig_write(b'W'))
    signal.signal(signal.SIGUSR2, lambda _s, _f: _sig_write(b'U'))
    signal.signal(signal.SIGTERM, lambda _s, _f: _sig_write(b'T'))
    if hasattr(signal, 'SIGHUP'):
        signal.signal(signal.SIGHUP, lambda _s, _f: _sig_write(b'T'))

    stdin_fd = sys.stdin.fileno()
    stdout_fd = sys.stdout.fileno()
    is_tty = os.isatty(stdin_fd)
    saved_termios = None
    if is_tty:
        try:
            saved_termios = termios.tcgetattr(stdin_fd)
            tty.setraw(stdin_fd)
        except termios.error:
            saved_termios = None

    auto_key = f'{os.getpid()}_{int(time.time())}'
    current_session = session
    is_reconnect = False
    session_lost_mode = ''
    exit_code = 0
    fallback_to_ssh = False
    banner_shown = False
    last_banner_key: tuple[str, str] | None = None
    last_disconnect_detail = ''

    def _show_banner(state: str, detail: str) -> None:
        nonlocal banner_shown, last_banner_key
        key = (state, ' '.join((detail or '').split()))
        if banner_shown and last_banner_key == key:
            return
        _write_banner(
            stdout_fd,
            host,
            current_session,
            state,
            detail,
            in_place=banner_shown,
        )
        banner_shown = True
        last_banner_key = key

    try:
        active_sock: socket.socket | None = sock
        while True:
            if active_sock is None:
                try:
                    active_sock = _connect_or_start_bridge(sock_path, allow_autostart)
                except OSError as exc:
                    _show_banner('bridge-down', str(exc))
                    if once:
                        exit_code = 255
                        break
                    time.sleep(0.5)
                    continue

            active_sock.setblocking(False)
            sock_fd = active_sock.fileno()
            out_buf = bytearray()
            in_buf = bytearray()
            pending_in = bytearray()
            unacked_rx = 0
            attached = False
            attach_retry_at: float | None = None
            attach_retry_attempt = 0
            retry_backoffs = (0.5, 1.0, 2.0, 3.0, 5.0)

            def _make_attach_frame(
                reconn: bool,
                *,
                force_create: bool = False,
                bare_shell: bool = False,
            ) -> bytes:
                c, r = _get_term_size(stdout_fd)
                payload: dict[str, object] = {
                    'host': host,
                    'session': current_session,
                    'ws_id': ws_id,
                    'client_id': str(opts['client_id'] or ''),
                    'dir': str(opts['dir'] or ''),
                    'exec_cmd': '' if (reconn or bare_shell) else str(opts['exec_cmd'] or ''),
                    'resurrect_cmd': '' if (reconn or bare_shell) else str(opts['resurrect_cmd'] or ''),
                    'prefill_cmd': '' if (reconn or bare_shell) else str(opts['prefill_cmd'] or ''),
                    'auto': bool(opts['auto']),
                    'auto_key': auto_key,
                    'once': once,
                    'connect_timeout': int(opts['connect_timeout']),
                    'cols': c,
                    'rows': r,
                    'term': os.environ.get('TERM') or 'xterm-kitty',
                    'colorterm': os.environ.get('COLORTERM') or 'truecolor',
                    'kitty_window_id': os.environ.get('KITTY_WINDOW_ID') or '',
                    'local_ctl_sock': _resolve_local_ctl_sock(host),
                    'is_reconnect': False if force_create else reconn,
                    'supports_host_rebooted': True,
                }
                if force_create:
                    payload['force_create'] = True
                    payload['bare_shell'] = bare_shell
                return mux_proto.encode_json_frame(1, mux_proto.MSG_ATTACH, payload)

            out_buf.extend(_make_attach_frame(is_reconnect))

            should_exit = False
            bridge_lost = False

            while not should_exit and not bridge_lost:
                rlist = [stdin_fd, sock_fd, sig_r]
                wlist = [sock_fd] if out_buf else []
                sel_timeout: float | None = None
                if attach_retry_at is not None:
                    sel_timeout = max(0.0, attach_retry_at - time.monotonic())
                try:
                    if sel_timeout is None:
                        rdy_r, rdy_w, _ = select.select(rlist, wlist, [])
                    else:
                        rdy_r, rdy_w, _ = select.select(rlist, wlist, [], sel_timeout)
                except InterruptedError:
                    continue
                except OSError:
                    bridge_lost = True
                    break

                if attach_retry_at is not None and time.monotonic() >= attach_retry_at:
                    attach_retry_at = None
                    out_buf.extend(_make_attach_frame(True))

                # 1. Signals
                if sig_r in rdy_r:
                    try:
                        sbytes = os.read(sig_r, 64)
                    except OSError:
                        sbytes = b''
                    for sb in sbytes:
                        if sb == ord('W'):
                            c, r = _get_term_size(stdout_fd)
                            out_buf.extend(mux_proto.encode_resize(1, c, r))
                        elif sb == ord('U'):
                            if not session_lost_mode:
                                if attach_retry_at is not None:
                                    attach_retry_at = None
                                    out_buf.extend(_make_attach_frame(True))
                                out_buf.extend(mux_proto.encode_json_frame(0, mux_proto.MSG_RETRY_NOW, {
                                    'host': host, 'reset': False,
                                }))
                        elif sb == ord('T'):
                            out_buf.extend(mux_proto.encode_frame(1, mux_proto.MSG_DETACH))
                            _flush_best_effort(active_sock, out_buf)
                            exit_code = 0
                            should_exit = True
                            break
                    if should_exit:
                        break

                # 2. Stdin
                if stdin_fd in rdy_r:
                    try:
                        data = os.read(stdin_fd, 8192)
                    except OSError:
                        data = b''
                    if not data:
                        out_buf.extend(mux_proto.encode_frame(1, mux_proto.MSG_DETACH))
                        _flush_best_effort(active_sock, out_buf)
                        exit_code = 0
                        should_exit = True
                        break
                    if attached:
                        out_buf.extend(mux_proto.encode_frame(1, mux_proto.MSG_PTY_IN, data))
                    elif not banner_shown:
                        if len(pending_in) < 65536:
                            pending_in.extend(data[: 65536 - len(pending_in)])
                    else:
                        for ch in data:
                            if ch in (13, 10):
                                if session_lost_mode == 'host_rebooted':
                                    if ws_id and _notify_kitty_local_signal('host_rebooted', host):
                                        _show_banner('connecting', 'opening resurrect screen…')
                                    else:
                                        session_lost_mode = ''
                                        out_buf.extend(_make_attach_frame(False, force_create=True))
                                        _show_banner('connecting', 'starting session…')
                                elif session_lost_mode == 'session_gone':
                                    session_lost_mode = ''
                                    out_buf.extend(_make_attach_frame(False, force_create=True))
                                    _show_banner('connecting', 'starting new shell…')
                                else:
                                    if attach_retry_at is not None:
                                        attach_retry_at = None
                                        out_buf.extend(_make_attach_frame(is_reconnect))
                                    out_buf.extend(mux_proto.encode_json_frame(0, mux_proto.MSG_RETRY_NOW, {
                                        'host': host, 'reset': False,
                                    }))
                                    _show_banner('connecting', 'retrying…')
                            elif session_lost_mode and ch in (ord('n'), ord('N')):
                                session_lost_mode = ''
                                out_buf.extend(_make_attach_frame(False, force_create=True, bare_shell=True))
                                _show_banner('connecting', 'starting new shell…')
                            elif not session_lost_mode and ch in (ord('r'), ord('R')):
                                if attach_retry_at is not None:
                                    attach_retry_at = None
                                    out_buf.extend(_make_attach_frame(is_reconnect))
                                out_buf.extend(mux_proto.encode_json_frame(0, mux_proto.MSG_RETRY_NOW, {
                                    'host': host, 'reset': True,
                                }))
                                _show_banner('connecting', 'resetting SSH…')
                            elif ch in (ord('q'), ord('Q'), 3):
                                out_buf.extend(mux_proto.encode_frame(1, mux_proto.MSG_DETACH))
                                _flush_best_effort(active_sock, out_buf)
                                exit_code = 0
                                should_exit = True
                                break
                        if should_exit:
                            break

                # 3. Flush outgoing frames
                if (sock_fd in rdy_w or out_buf) and out_buf:
                    try:
                        sent = active_sock.send(out_buf)
                        if sent > 0:
                            del out_buf[:sent]
                    except BlockingIOError:
                        pass
                    except OSError:
                        bridge_lost = True
                        break

                # 4. Read incoming frames from bridge
                if sock_fd in rdy_r:
                    eof = False
                    while True:
                        try:
                            chunk = active_sock.recv(32768)
                            if not chunk:
                                eof = True
                                break
                            in_buf.extend(chunk)
                        except BlockingIOError:
                            break
                        except OSError:
                            eof = True
                            break
                    try:
                        frames = mux_proto.drain_frames(in_buf)
                    except ValueError:
                        bridge_lost = True
                        break

                    for _sid, mtype, _fl, payload in frames:
                        if mtype == mux_proto.MSG_PTY_OUT:
                            if payload:
                                if not _write_all_fd(stdout_fd, payload):
                                    exit_code = 0
                                    should_exit = True
                                    break
                                unacked_rx += len(payload)
                                if unacked_rx >= mux_proto.WINDOW_UPDATE_THRESHOLD:
                                    out_buf.extend(mux_proto.encode_window_update(1, unacked_rx))
                                    unacked_rx = 0
                        elif mtype == mux_proto.MSG_ATTACH_OK:
                            info = mux_proto.decode_json_payload(payload)
                            if info.get('session'):
                                current_session = str(info['session'])
                            if banner_shown:
                                _clear_banner_in_place(stdout_fd)
                            if info.get('reconnected') or banner_shown:
                                _write_all_fd(stdout_fd, mux_proto.TTY_CLEANUP_SEQ)
                            attached = True
                            session_lost_mode = ''
                            banner_shown = False
                            last_banner_key = None
                            last_disconnect_detail = ''
                            is_reconnect = True
                            attach_retry_at = None
                            attach_retry_attempt = 0
                            _notify_kitty_pane_attach()
                            c, r = _get_term_size(stdout_fd)
                            out_buf.extend(mux_proto.encode_resize(1, c, r))
                            if pending_in:
                                mv = bytes(pending_in)
                                pending_in.clear()
                                for off in range(0, len(mv), mux_proto.PTY_CHUNK_MAX):
                                    out_buf.extend(
                                        mux_proto.encode_frame(
                                            1,
                                            mux_proto.MSG_PTY_IN,
                                            mv[off : off + mux_proto.PTY_CHUNK_MAX],
                                        )
                                    )
                        elif mtype == mux_proto.MSG_TUNNEL_STATE:
                            ts = mux_proto.decode_json_payload(payload)
                            st_str = str(ts.get('state') or '')
                            det = ' '.join(str(ts.get('detail') or '').split())
                            if st_str in ('disconnected', 'paused', 'error', 'connecting') and (is_reconnect or st_str != 'connecting'):
                                attached = False
                                pending_in.clear()
                                disp_det = det
                                if st_str == 'disconnected':
                                    if det:
                                        last_disconnect_detail = det
                                    retry_in = ts.get('retry_in')
                                    if isinstance(retry_in, (int, float)) and retry_in > 0:
                                        suffix = f'retry in {retry_in:g}s'
                                        disp_det = f'{det} ({suffix})' if det else suffix
                                elif st_str == 'paused':
                                    if det:
                                        last_disconnect_detail = det
                                    if ts.get('auth_failed') and 'auth' not in det.lower():
                                        disp_det = f'{det} — auth required' if det else 'auth required'
                                elif st_str == 'connecting' and last_disconnect_detail:
                                    disp_det = f'{det} ({last_disconnect_detail})' if det else last_disconnect_detail
                                _show_banner(st_str, disp_det)
                                if once and st_str in ('error', 'paused'):
                                    exit_code = 255
                                    should_exit = True
                                    break
                        elif mtype == mux_proto.MSG_ATTACH_ERR:
                            ae = mux_proto.decode_json_payload(payload)
                            code = str(ae.get('code') or 'error')
                            msg = str(ae.get('message') or '')
                            retryable = bool(ae.get('retryable'))
                            if code == 'relay_not_found' and allow_fallback and not is_reconnect:
                                fallback_to_ssh = True
                                should_exit = True
                                break
                            attached = False
                            pending_in.clear()
                            if code in ('host_rebooted', 'session_gone'):
                                session_lost_mode = code
                                attach_retry_at = None
                                if code == 'host_rebooted' and ws_id:
                                    _notify_kitty_local_signal('host_rebooted', host)
                                _show_banner(code, msg)
                                if once:
                                    exit_code = 1
                                    should_exit = True
                                    break
                                continue
                            if not retryable or once:
                                _show_banner(code, msg)
                                exit_code = 1
                                should_exit = True
                                break
                            delay = retry_backoffs[min(attach_retry_attempt, len(retry_backoffs) - 1)]
                            attach_retry_attempt += 1
                            attach_retry_at = time.monotonic() + delay
                            is_reconnect = True
                            _show_banner(
                                code,
                                f'{msg} (retry in {delay:g}s)' if msg else f'retrying in {delay:g}s',
                            )
                        elif mtype == mux_proto.MSG_EXITED:
                            code, _reason = mux_proto.decode_exited(payload)
                            exit_code = code
                            should_exit = True
                            break

                    if out_buf and not should_exit:
                        try:
                            sent = active_sock.send(out_buf)
                            if sent > 0:
                                del out_buf[:sent]
                        except (BlockingIOError, OSError):
                            pass

                    if eof and not should_exit:
                        bridge_lost = True
                        break

            try:
                active_sock.close()
            except OSError:
                pass
            active_sock = None

            if should_exit:
                break
            if once:
                exit_code = 255
                break
            is_reconnect = True
            _show_banner('reconnecting', 'bridge connection lost')
            time.sleep(0.2)
    finally:
        if saved_termios is not None:
            try:
                termios.tcsetattr(stdin_fd, termios.TCSANOW, saved_termios)
            except termios.error:
                pass
        for pfd in (sig_r, sig_w):
            try:
                os.close(pfd)
            except OSError:
                pass
        if not fallback_to_ssh and os.isatty(stdout_fd):
            if banner_shown:
                _write_all_fd(stdout_fd, b'\r\n')
            _write_all_fd(stdout_fd, mux_proto.TTY_CLEANUP_SEQ)

    if fallback_to_ssh:
        _exec_ssh_py_fallback(raw_argv)
    return exit_code


def _flush_best_effort(sock: socket.socket, out_buf: bytearray) -> None:
    deadline = time.monotonic() + 0.1
    while out_buf and time.monotonic() < deadline:
        try:
            sent = sock.send(out_buf)
            if sent > 0:
                del out_buf[:sent]
            else:
                break
        except BlockingIOError:
            select.select([], [sock.fileno()], [], 0.02)
        except OSError:
            break


if __name__ == '__main__':
    raise SystemExit(main())
