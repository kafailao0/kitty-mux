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
        'auto_wake': True,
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
            out['auto_wake'] = False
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


def _kitty_state_dir() -> str:
    override = (os.environ.get('KITTY_MUX_STATE_DIR') or '').strip()
    if override:
        return os.path.expanduser(override)
    xdg = (os.environ.get('XDG_STATE_HOME') or '').strip()
    return os.path.join(os.path.expanduser(xdg) if xdg else os.path.expanduser('~/.local/state'), 'kitty')


def _notify_kitty_local_signal(kind: str, payload: str = '') -> bool:
    """Best-effort local ctl signal to Kitty (`pane_attach`, `host_rebooted`, etc.)."""
    raw_wid = (os.environ.get('KITTY_WINDOW_ID') or '').strip()
    kpid = _kitty_pid_str()
    if not raw_wid.isdigit() or not kpid.isdigit():
        return False
    sock_path = os.path.join(_kitty_state_dir(), f'kmux-ctl-{kpid}-local.sock')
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


def _request_kitty_before_reconnect(
    host: str,
    *,
    reset: bool,
    auth_failed: bool,
    reason: str = '',
) -> bool:
    """Ask Kitty's local ctl socket if an external plugin handles pre-reconnect prep for `host`."""
    raw_wid = (os.environ.get('KITTY_WINDOW_ID') or '').strip()
    kpid = _kitty_pid_str()
    if not raw_wid.isdigit() or not kpid.isdigit():
        return False
    sock_path = os.path.join(_kitty_state_dir(), f'kmux-ctl-{kpid}-local.sock')
    if not os.path.exists(sock_path):
        return False
    payload_str = json.dumps({
        'host': host,
        'reset': bool(reset),
        'auth_failed': bool(auth_failed),
        'auto': False,
        'reason': str(reason or '')[:240],
    }, separators=(',', ':'))
    req = (json.dumps({
        'op': 'signal',
        'window_id': int(raw_wid),
        'kind': 'before_reconnect',
        'payload': payload_str,
    }, separators=(',', ':')) + '\n').encode('utf-8')
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        s.connect(sock_path)
        s.sendall(req)
        buf = bytearray()
        while b'\n' not in buf and len(buf) < 4096:
            chunk = s.recv(1024)
            if not chunk:
                break
            buf.extend(chunk)
        if not buf:
            return False
        resp = json.loads(buf.decode('utf-8', errors='replace').splitlines()[0])
        return bool(isinstance(resp, dict) and resp.get('ok') and resp.get('handled'))
    except (OSError, ValueError):
        return False
    finally:
        s.close()


def _resolve_local_ctl_sock(host: str) -> str:
    state_dir = _kitty_state_dir()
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


def _format_banner_bytes(
    host: str,
    session: str,
    state: str,
    detail: str,
    cols: int,
    *,
    in_place: bool,
    include_cleanup: bool,
    rows: int = 24,
    headline: str = '',
    meta: str = '',
    can_wake: bool = False,
) -> bytes:
    """Format an alternate-screen TUI frame guaranteed never to wrap or scroll on updates."""
    import reconnect_ui  # Lazy import so steady-state startup/RSS is unaffected

    lbl = session or 'auto'
    default_actions: list[tuple[str, str]] = [('Enter', 'retry')]
    if can_wake:
        default_actions.append(('w', 'wake'))
    default_actions.extend([('r', 'reset'), ('q', 'close')])

    if state == 'host_rebooted':
        eff_headline = headline or 'Host rebooted — remote sessions lost'
        actions = [('Enter', 'resurrect'), ('n', 'new shell'), ('q', 'close')]
    elif state == 'session_gone':
        eff_headline = headline or 'Remote session ended'
        actions = [('Enter', 'new shell'), ('q', 'close')]
    elif state == 'waking':
        eff_headline = headline or f'Waking {host} via Wake-on-LAN…'
        actions = default_actions
    elif state == 'paused':
        eff_headline = headline or 'Auto-reconnect paused'
        actions = default_actions
    elif state == 'bridge-down':
        eff_headline = headline or 'Local mux bridge unavailable'
        actions = default_actions
    elif state == 'disconnected':
        eff_headline = headline or 'Connection lost'
        actions = default_actions
    elif state in ('connecting', 'reconnecting'):
        eff_headline = headline or 'Reconnecting…'
        actions = default_actions
    else:
        eff_headline = headline or 'Connection error'
        actions = default_actions

    frame = reconnect_ui.render_reconnect_screen(
        host,
        lbl,
        state,
        cols,
        rows,
        headline=eff_headline,
        detail=detail,
        meta=meta,
        actions=actions,
    ).encode('utf-8')

    parts: list[bytes] = []
    if not in_place:
        if include_cleanup:
            parts.append(mux_proto.TTY_CLEANUP_SEQ)
        parts.append(reconnect_ui.ALT_SCREEN_ENTER.encode('utf-8'))
    parts.append(frame)
    return b''.join(parts)


def _clear_banner_in_place(stdout_fd: int) -> None:
    _write_all_fd(stdout_fd, b'\x1b[?25h\x1b[?1049l')


def _write_banner(
    stdout_fd: int,
    host: str,
    session: str,
    state: str,
    detail: str,
    *,
    in_place: bool = False,
    headline: str = '',
    meta: str = '',
    can_wake: bool = False,
) -> None:
    cols, rows = _get_term_size(stdout_fd)
    data = _format_banner_bytes(
        host,
        session,
        state,
        detail,
        cols,
        rows=rows,
        in_place=in_place,
        include_cleanup=not in_place,
        headline=headline,
        meta=meta,
        can_wake=can_wake,
    )
    _write_all_fd(stdout_fd, data)


def _self_code_mtime() -> float:
    best = 0.0
    for p in (__file__, getattr(mux_proto, '__file__', '')):
        if not p:
            continue
        try:
            mt = os.path.getmtime(p)
            if mt > best:
                best = mt
        except OSError:
            pass
    return best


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
    start_code_mtime = _self_code_mtime()
    current_session = session
    is_reconnect = False
    session_lost_mode = ''
    exit_code = 0
    fallback_to_ssh = False
    reexec_self = False
    banner_shown = False
    last_banner_key: tuple[str, str, str, str, bool] | None = None
    last_banner_state = ''
    last_banner_detail = ''
    last_banner_headline = ''
    last_banner_meta = ''
    last_disconnect_detail = ''
    last_auth_failed = False
    can_wake: bool | None = None
    use_tui_banner = is_tty and os.isatty(stdout_fd) and not once

    def _effective_can_wake() -> bool:
        nonlocal can_wake
        if can_wake is not None:
            return can_wake
        try:
            import ssh_util  # Lazy import so steady-state startup/RSS is unaffected
            can_wake = bool(ssh_util.is_wol_host(host))
        except Exception:
            can_wake = False
        return can_wake

    def _show_banner(
        state: str,
        detail: str,
        *,
        headline: str = '',
        meta: str = '',
        force: bool = False,
    ) -> None:
        nonlocal banner_shown, last_banner_key, last_banner_state
        nonlocal last_banner_detail, last_banner_headline, last_banner_meta
        clean_det = ' '.join((detail or '').split())
        clean_hl = ' '.join((headline or '').split())
        clean_meta = ' '.join((meta or '').split())
        eff_wake = _effective_can_wake()
        key = (state, clean_det, clean_hl, clean_meta, eff_wake)
        last_banner_state = state
        last_banner_detail = clean_det
        last_banner_headline = clean_hl
        last_banner_meta = clean_meta
        if not use_tui_banner:
            last_banner_key = key
            return
        if not force and banner_shown and last_banner_key == key:
            return
        _write_banner(
            stdout_fd,
            host,
            current_session,
            state,
            clean_det,
            in_place=banner_shown,
            headline=clean_hl,
            meta=clean_meta,
            can_wake=eff_wake,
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
                    'auto_wake': bool(opts['auto_wake']),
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
                            if banner_shown and last_banner_state:
                                _show_banner(
                                    last_banner_state,
                                    last_banner_detail,
                                    headline=last_banner_headline,
                                    meta=last_banner_meta,
                                    force=True,
                                )
                        elif sb == ord('U'):
                            if not session_lost_mode:
                                if attach_retry_at is not None:
                                    attach_retry_at = None
                                    out_buf.extend(_make_attach_frame(True))
                                if not attached:
                                    out_buf.extend(mux_proto.encode_json_frame(0, mux_proto.MSG_RETRY_NOW, {
                                        'host': host, 'reset': False, 'skip_hook': True,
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
                                    if _request_kitty_before_reconnect(
                                        host,
                                        reset=False,
                                        auth_failed=last_auth_failed,
                                        reason=last_disconnect_detail,
                                    ):
                                        _show_banner(
                                            'connecting',
                                            last_disconnect_detail,
                                            headline='Preparing connection…',
                                        )
                                    else:
                                        out_buf.extend(mux_proto.encode_json_frame(0, mux_proto.MSG_RETRY_NOW, {
                                            'host': host, 'reset': False,
                                        }))
                                        _show_banner('connecting', last_disconnect_detail, headline='Reconnecting…')
                            elif session_lost_mode and ch in (ord('n'), ord('N')):
                                session_lost_mode = ''
                                out_buf.extend(_make_attach_frame(False, force_create=True, bare_shell=True))
                                _show_banner('connecting', 'starting new shell…')
                            elif not session_lost_mode and ch in (ord('w'), ord('W')) and _effective_can_wake():
                                if attach_retry_at is not None:
                                    attach_retry_at = None
                                    out_buf.extend(_make_attach_frame(is_reconnect))
                                out_buf.extend(mux_proto.encode_json_frame(0, mux_proto.MSG_RETRY_NOW, {
                                    'host': host, 'reset': True, 'wake': True, 'force_wake': True,
                                }))
                                _show_banner(
                                    'waking',
                                    last_disconnect_detail,
                                    headline=f'Waking {host} via Wake-on-LAN…',
                                )
                            elif not session_lost_mode and ch in (ord('r'), ord('R')):
                                if attach_retry_at is not None:
                                    attach_retry_at = None
                                    out_buf.extend(_make_attach_frame(is_reconnect))
                                if _request_kitty_before_reconnect(
                                    host,
                                    reset=True,
                                    auth_failed=last_auth_failed,
                                    reason=last_disconnect_detail,
                                ):
                                    _show_banner(
                                        'connecting',
                                        last_disconnect_detail,
                                        headline='Preparing connection & resetting SSH…',
                                    )
                                else:
                                    out_buf.extend(mux_proto.encode_json_frame(0, mux_proto.MSG_RETRY_NOW, {
                                        'host': host, 'reset': True,
                                    }))
                                    _show_banner('connecting', last_disconnect_detail, headline='Resetting SSH…')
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
                            last_banner_state = ''
                            last_banner_detail = ''
                            last_banner_headline = ''
                            last_banner_meta = ''
                            last_disconnect_detail = ''
                            last_auth_failed = False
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
                            if 'can_wake' in ts:
                                can_wake = bool(ts.get('can_wake'))
                            if st_str in ('disconnected', 'paused', 'error', 'connecting', 'waking') and (is_reconnect or st_str != 'connecting'):
                                attached = False
                                pending_in.clear()
                                disp_det = det
                                disp_hl = ''
                                disp_meta = ''
                                att_num = ts.get('attempt')
                                if isinstance(att_num, int) and att_num > 1:
                                    disp_meta = f'attempt #{att_num}'
                                if st_str == 'disconnected':
                                    if det:
                                        last_disconnect_detail = det
                                    last_auth_failed = bool(ts.get('auth_failed'))
                                    retry_in = ts.get('retry_in')
                                    if isinstance(retry_in, (int, float)) and retry_in > 0:
                                        disp_hl = f'Reconnecting in {retry_in:g}s…'
                                elif st_str == 'paused':
                                    if det:
                                        last_disconnect_detail = det
                                    last_auth_failed = bool(ts.get('auth_failed'))
                                    if last_auth_failed:
                                        disp_hl = 'Auth required — auto-reconnect paused'
                                elif st_str == 'waking':
                                    disp_hl = det or f'Waking {host} via Wake-on-LAN…'
                                    disp_det = last_disconnect_detail
                                elif st_str == 'connecting':
                                    if ts.get('preparing'):
                                        disp_hl = 'Preparing connection…'
                                        disp_det = det or last_disconnect_detail
                                    elif det and 'is awake' in det:
                                        disp_hl = det
                                        disp_det = ''
                                    else:
                                        disp_hl = f'Reconnecting ({det})…' if det else 'Reconnecting…'
                                        disp_det = last_disconnect_detail
                                _show_banner(st_str, disp_det, headline=disp_hl, meta=disp_meta)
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
            if (
                start_code_mtime > 0.0
                and sys.argv
                and _self_code_mtime() > start_code_mtime
                and os.path.realpath(sys.argv[0]) == os.path.realpath(__file__)
                and (not bool(opts['auto']) or bool(current_session))
            ):
                reexec_self = True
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
        if os.isatty(stdout_fd):
            if banner_shown:
                _clear_banner_in_place(stdout_fd)
            if not fallback_to_ssh and not reexec_self:
                _write_all_fd(stdout_fd, mux_proto.TTY_CLEANUP_SEQ)
        if not fallback_to_ssh and not reexec_self and not banner_shown and exit_code != 0 and last_banner_detail:
            try:
                sys.stderr.write(f'mux_attach.py: {host}: {last_banner_detail}\n')
                sys.stderr.flush()
            except OSError:
                pass

    if fallback_to_ssh:
        _exec_ssh_py_fallback(raw_argv)
    if reexec_self:
        reexec_args: list[str] = []
        replaced_sess = False
        i_a = 0
        while i_a < len(raw_argv):
            tok = raw_argv[i_a]
            if tok == '--auto' and current_session:
                i_a += 1
                continue
            if tok in ('-s', '--session') and i_a + 1 < len(raw_argv) and current_session:
                reexec_args.extend(['--session', current_session])
                replaced_sess = True
                i_a += 2
                continue
            if tok.startswith('--session=') and current_session:
                reexec_args.append(f'--session={current_session}')
                replaced_sess = True
                i_a += 1
                continue
            reexec_args.append(tok)
            i_a += 1
        if current_session and not replaced_sess:
            reexec_args.insert(0, f'--session={current_session}')
        if '--no-auto-wake' not in reexec_args:
            reexec_args.insert(0, '--no-auto-wake')
        os.execv(sys.executable, [sys.executable, sys.argv[0], *reexec_args])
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
