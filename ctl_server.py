"""Host-scoped local Unix socket JSON-RPC server for `kmux-ctl` inside Kitty.

Each connected remote host gets its own local Unix domain socket:
    ~/.local/state/kitty/kmux-ctl-<kitty_pid>-<safe_host>.sock

SSH RemoteForward maps `/run/user/$UID/kmux-ctl-<client_id>.sock` on host `H`
directly to `kmux-ctl-<kitty_pid>-<safe_host>.sock`, so Kitty intrinsically knows
which host originated every request (zero tokens, unforgeable, takeover-safe).

All UI mutations are dispatched onto Kitty's main thread via `add_timer` +
`wakeup_main_loop()` and strictly scoped to windows/tabs belonging to `bound_host`
(across any session on that host, never local tabs or other hosts).
"""

from __future__ import annotations

from contextlib import suppress
import hashlib
import json
import os
import re
import shlex
import socket
import sys
import threading
import time
import uuid
from typing import Any

from . import mux as shpool_mux
from . import state as shpool_state

STATE_DIR = os.path.expanduser('~/.local/state/kitty')
_LOCK = threading.Lock()
_SERVERS: dict[str, '_HostCtlServer'] = {}  # host -> server
_WAITERS: dict[str, threading.Event] = {}    # wait_token -> Event (set when overlay/pane closes)
_WAIT_WINDOWS: dict[str, int] = {}           # wait_token -> window_id (fallback poll for overlay close)
_WAIT_RESULTS: dict[str, int] = {}
_BOSS_REF: list[Any] = [None]
_PENDING: list[tuple[Any, threading.Event, list[Any]]] = []
_DRAIN_TIMER_STARTED = False


def safe_host_slug(host: str) -> str:
    h = (host or '').strip()
    if not h:
        return 'local'
    clean = re.sub(r'[^a-zA-Z0-9._-]', '_', h)
    if len(clean) > 36:
        digest = hashlib.sha256(h.encode('utf-8')).hexdigest()[:8]
        clean = f'{clean[:27]}_{digest}'
    return clean


def local_ctl_sock_path(host: str, kitty_pid: int | None = None) -> str:
    pid = int(kitty_pid or os.getpid())
    return os.path.join(STATE_DIR, f'kmux-ctl-{pid}-{safe_host_slug(host)}.sock')


def notify_window_closed(window: Any) -> None:
    """Called from watcher `on_close` to unblock any `kmux-ctl ... --wait` caller."""
    if window is None:
        return
    uv = getattr(window, 'user_vars', None) or {}
    token = (uv.get('kmux_wait_token') or '').strip()
    if not token:
        return
    with _LOCK:
        ev = _WAITERS.get(token)
        _WAIT_RESULTS[token] = 0
    if ev is not None:
        ev.set()


def _window_host(window: Any) -> str:
    if window is None or getattr(window, 'destroyed', False):
        return ''
    from . import registry
    from . import remote_context
    ident = registry.resolve_pane_identity(window)
    if ident and ident.get('host'):
        return str(ident['host']).strip()
    ctx = remote_context.detect_remote_context(window)
    return (ctx.get('host') or '').strip()


def _host_matches(win_host: str, bound_host: str) -> bool:
    if bound_host == 'local':
        return (not win_host) or shpool_state.is_local_host(win_host)
    return bool(win_host) and win_host == bound_host


def _find_host_windows(boss: Any, bound_host: str) -> list[tuple[Any, Any, Any]]:
    """Return [(tab_manager, tab, window), ...] for all live windows belonging to `bound_host`."""
    out: list[tuple[Any, Any, Any]] = []
    for tm in getattr(boss, 'all_tab_managers', ()) or ():
        for t in getattr(tm, 'tabs', ()) or ():
            for w in getattr(t, 'windows', ()) or ():
                if getattr(w, 'destroyed', False):
                    continue
                if _host_matches(_window_host(w), bound_host):
                    out.append((tm, t, w))
    return out


def _find_caller_context(
    boss: Any,
    bound_host: str,
    caller_session: str = '',
    caller_ws_id: str = '',
) -> tuple[Any, Any, Any] | None:
    """Locate the (tm, tab, window) on `bound_host` that originated a `kmux-ctl` call."""
    candidates = _find_host_windows(boss, bound_host)
    if not candidates:
        return None
    if caller_session:
        for tm, t, w in candidates:
            uv = getattr(w, 'user_vars', None) or {}
            if (uv.get('shpool_session') or '').strip() == caller_session:
                return (tm, t, w)
    if caller_ws_id:
        for tm, t, w in candidates:
            uv = getattr(w, 'user_vars', None) or {}
            if (uv.get('shpool_ws_id') or '').strip() == caller_ws_id:
                return (tm, t, w)
    # Prefer currently focused window on bound_host
    active_win = getattr(boss, 'active_window', None)
    for tm, t, w in candidates:
        if w is active_win:
            return (tm, t, w)
    return candidates[0]


def _drain_pending(_tid: int | None = None) -> None:
    boss = _BOSS_REF[0]
    if _WAIT_WINDOWS and boss is not None:
        wmap = getattr(boss, 'window_id_map', None) or {}
        finished_tokens: list[str] = []
        with _LOCK:
            for tok, wid in list(_WAIT_WINDOWS.items()):
                w = wmap.get(wid)
                if w is None or getattr(w, 'destroyed', False):
                    finished_tokens.append(tok)
                    _WAIT_WINDOWS.pop(tok, None)
                    _WAIT_RESULTS[tok] = 0
        for tok in finished_tokens:
            with _LOCK:
                ev = _WAITERS.get(tok)
            if ev is not None:
                ev.set()

    if not _PENDING:
        return
    with _LOCK:
        batch = list(_PENDING)
        _PENDING.clear()
    for fn, done, box in batch:
        try:
            box[1] = fn(boss)
            box[0] = True
        except Exception as err:
            box[0] = False
            box[1] = str(err)
        finally:
            done.set()


def _ensure_drain_timer() -> None:
    global _DRAIN_TIMER_STARTED
    if _DRAIN_TIMER_STARTED or threading.current_thread() is not threading.main_thread():
        return
    try:
        from kitty.fast_data_types import add_timer
        add_timer(_drain_pending, 0.03, True)
        _DRAIN_TIMER_STARTED = True
    except Exception:
        pass


def _run_on_main_thread(boss: Any, fn: Any, timeout: float = 8.0) -> tuple[bool, Any]:
    """Execute `fn(boss)` synchronously on Kitty's main thread and return `(ok, result_or_err)`."""
    if threading.current_thread() is threading.main_thread():
        try:
            return (True, fn(boss))
        except Exception as err:
            return (False, str(err))

    done = threading.Event()
    box: list[Any] = [False, 'timeout']
    with _LOCK:
        _PENDING.append((fn, done, box))
    with suppress(Exception):
        from kitty.fast_data_types import wakeup_main_loop
        wakeup_main_loop()

    if not done.wait(timeout=timeout):
        return (False, 'Kitty main thread timed out')
    return (bool(box[0]), box[1])


def _build_remote_exec_cmd(
    host: str,
    cwd: str,
    cmd_args: list[str],
    env_map: dict[str, str],
) -> list[str]:
    """Build SSH command to run an ephemeral remote command (overlay or ephemeral split)."""
    parts: list[str] = ['export KMUX_MANAGED=1']
    if cwd:
        parts.append(f'cd {shlex.quote(cwd)} 2>/dev/null || true')
    for k, v in (env_map or {}).items():
        if re.match(r'^[A-Za-z_][A-Za-z0-9_]*$', str(k)):
            parts.append(f'export {k}={shlex.quote(str(v))}')
    if cmd_args:
        cmd_str = ' '.join(shlex.quote(str(a)) for a in cmd_args)
        parts.append(f'exec {cmd_str}')
    else:
        parts.append('exec "${SHELL:-/bin/sh}" -l')
    script = '; '.join(parts)
    if shpool_state.is_local_host(host):
        return ['bash', '-lc', script]
    from . import ssh_util
    return ssh_util.ssh_argv(
        host,
        f'bash -lc {shlex.quote(script)}',
        force_tty=True,
        connect_timeout=10,
    )


def _handle_request_on_main(boss: Any, bound_host: str, req: dict[str, Any]) -> dict[str, Any]:
    op = str(req.get('op') or '').strip().lower()
    caller_sess = str(req.get('caller_session') or req.get('session') or '').strip()
    caller_ws_id = str(req.get('caller_ws_id') or req.get('ws_id') or '').strip()

    if op == 'ping':
        wins = _find_host_windows(boss, bound_host)
        sessions: list[str] = []
        for _tm, _t, w in wins:
            sn = shpool_state.window_session_name(w)
            if sn and sn not in sessions:
                sessions.append(sn)
        return {
            'ok': True,
            'host': bound_host,
            'kitty_pid': os.getpid(),
            'windows': len(wins),
            'sessions': sessions,
        }

    if op == 'focus':
        target = str(req.get('target') or '').strip()
        if not target:
            return {'ok': False, 'error': 'missing target'}
        from kitty.fast_data_types import focus_os_window

        wins = _find_host_windows(boss, bound_host)
        for tm, t, w in wins:
            uv = getattr(w, 'user_vars', None) or {}
            ws_id = (uv.get('shpool_ws_id') or '').strip()
            ws_name = (uv.get('shpool_ws_name') or '').strip()
            sess = (uv.get('shpool_session') or '').strip()
            if target in (sess, ws_id, ws_name, str(w.id), str(t.id)):
                ow_id = getattr(tm, 'os_window_id', None)
                with suppress(Exception):
                    tm.set_active_tab(t)
                with suppress(Exception):
                    t.set_active_window(w)
                if ow_id is not None:
                    with suppress(Exception):
                        focus_os_window(ow_id)
                with suppress(Exception):
                    shpool_state.sync_tab_bar_filter(boss)
                with suppress(Exception):
                    tm.mark_tab_bar_dirty()
                return {'ok': True, 'window_id': w.id, 'tab_id': t.id, 'session': sess}
        return {'ok': False, 'error': f'target {target!r} not found on host {bound_host}'}

    if op == 'close':
        target = str(req.get('target') or caller_sess or '').strip()
        wins = _find_host_windows(boss, bound_host)
        matched = None
        if target:
            for _tm, _t, w in wins:
                uv = getattr(w, 'user_vars', None) or {}
                if target in ((uv.get('shpool_session') or '').strip(), str(w.id)):
                    matched = w
                    break
        elif wins:
            ctx = _find_caller_context(boss, bound_host, caller_sess, caller_ws_id)
            matched = ctx[2] if ctx else None
        if matched is None:
            return {'ok': False, 'error': f'pane {target!r} not found on host {bound_host}'}
        wid = matched.id
        boss.close_windows_no_confirm([matched])
        return {'ok': True, 'closed_window_id': wid}

    if op == 'set_var':
        from . import registry
        key = str(req.get('key') or '').strip()
        val = str(req.get('value') or '')
        target = str(req.get('target') or caller_sess or '').strip()
        if not key:
            return {'ok': False, 'error': 'missing key'}
        if key not in registry.ALLOWED_CTL_SET_VAR_KEYS:
            return {'ok': False, 'error': f'key {key!r} is not writable via set_var'}
        if not target:
            return {'ok': False, 'error': 'missing target session or window id'}
        ctx = None
        for cand_tm, cand_t, cand_w in _find_host_windows(boss, bound_host):
            ident_c = registry.resolve_pane_identity(cand_w) or {}
            if target in ((ident_c.get('session') or '').strip(), str(cand_w.id)):
                ctx = (cand_tm, cand_t, cand_w)
                break
        if ctx is None:
            return {'ok': False, 'error': f'target {target!r} not found on host {bound_host}'}
        tm, _t, w = ctx
        if key == 'agent_status' and val == 'done' and getattr(w, 'is_focused', False):
            val = 'idle'
        uv = getattr(w, 'user_vars', None)
        if isinstance(uv, dict):
            if val:
                uv[key] = val
            else:
                uv.pop(key, None)
        with suppress(Exception):
            tm.mark_tab_bar_dirty()
        return {'ok': True, 'window_id': w.id, 'key': key}

    if op in ('new_tab', 'split', 'overlay'):
        ctx = _find_caller_context(boss, bound_host, caller_sess, caller_ws_id)
        if ctx is None:
            return {'ok': False, 'error': f'no open Kitty window for host {bound_host}'}
        tm, tab, orig_win = ctx
        cwd = str(req.get('cwd') or '').strip()
        title = str(req.get('title') or '').strip()
        cmd_args = [str(x) for x in (req.get('cmd') or [])]
        env_map = req.get('env') if isinstance(req.get('env'), dict) else {}
        dont_take_focus = bool(req.get('dont_take_focus'))
        ephemeral = bool(req.get('ephemeral')) or (op == 'overlay') or bool(cmd_args)
        wait_token = str(req.get('wait_token') or '').strip()

        os_wid = getattr(tm, 'os_window_id', None)
        ws_meta = shpool_state.get_workspace_for_window(orig_win)
        tab_session = shpool_state.tab_session_name(tab)

        # Ensure target tab (and caller pane for splits) is active for boss.launch
        prev_tab = getattr(tm, 'active_tab', None)
        if prev_tab is not tab:
            with suppress(Exception):
                tm.set_active_tab(tab)
        if op == 'split':
            with suppress(Exception):
                tab.set_active_window(orig_win)

        launch_args: list[str] = []
        if op == 'overlay':
            launch_args.append('--type=overlay')
        elif op == 'new_tab':
            launch_args.append('--type=tab')
        else:
            direction = str(req.get('dir') or req.get('direction') or 'down').strip().lower()
            axis = 'vsplit' if direction in ('left', 'right', 'vsplit') else 'hsplit'
            launch_args.append(f'--location={axis}')
            bias = req.get('bias')
            if bias is not None:
                launch_args.append(f'--bias={bias}')
            with suppress(Exception):
                tab.goto_layout('splits')

        if tab_session and op in ('new_tab', 'split'):
            launch_args.append(f'--add-to-session={tab_session}')
        if title:
            launch_args.append(f'--title={title}')
            if op == 'new_tab':
                launch_args.append(f'--tab-title={title}')
                launch_args.append(f'--var=tab_name={title}')
        if dont_take_focus and op != 'split':
            launch_args.append('--keep-focus')
        launch_args.append(f'--var=kmux_ctl_host={bound_host}')
        if wait_token:
            launch_args.append(f'--var=kmux_wait_token={wait_token}')

        new_sess_name = ''
        if not ephemeral and ws_meta and os_wid is not None:
            # Managed zmx pane inside the caller's workspace
            ws_sname = ws_meta.get('session_name') or shpool_state.make_kitty_session_name(
                ws_meta['host'], ws_meta['ws_id']
            )
            seq = shpool_state.allocate_next_pane_seq(os_wid, session_name=ws_sname)
            new_sess_name = shpool_mux.make_pty_name(ws_meta['ws_id'], seq)
            launch_args.extend([
                f'--var=shpool_host={ws_meta["host"]}',
                f'--var=shpool_session={new_sess_name}',
                f'--var=shpool_ws_id={ws_meta["ws_id"]}',
                f'--var=shpool_ws_name={ws_meta.get("ws_name") or ws_meta["ws_id"]}',
            ])
            if cwd:
                launch_args.append(f'--var=remote_cwd={cwd}')
            shpool_script = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'ssh.py')
            py_bin = sys.executable or '/usr/bin/python3'
            if not os.path.exists(py_bin) or 'kitty' in os.path.basename(py_bin).lower():
                py_bin = '/usr/bin/python3'
            launch_args.extend([
                py_bin,
                shpool_script,
                '--session', new_sess_name,
                '--ws-id', ws_meta['ws_id'],
            ])
            if ws_meta.get('client_id'):
                launch_args.extend(['--client-id', ws_meta['client_id']])
            if cwd:
                launch_args.extend(['--dir', cwd])
            launch_args.append(ws_meta['host'])
        else:
            if ws_meta and op in ('new_tab', 'split'):
                launch_args.extend([
                    f'--var=shpool_host={ws_meta["host"]}',
                    f'--var=shpool_ws_id={ws_meta["ws_id"]}',
                    f'--var=shpool_ws_name={ws_meta.get("ws_name") or ws_meta["ws_id"]}',
                ])
                if cwd:
                    launch_args.append(f'--var=remote_cwd={cwd}')
            launch_args.extend(_build_remote_exec_cmd(bound_host, cwd, cmd_args, env_map))

        new_win = boss.launch(*launch_args)
        if new_win is None and wait_token:
            for w in getattr(tab, 'windows', ()) or ():
                if (getattr(w, 'user_vars', None) or {}).get('kmux_wait_token') == wait_token:
                    new_win = w
                    break
        if wait_token:
            if new_win is not None:
                with _LOCK:
                    _WAIT_WINDOWS[wait_token] = new_win.id
            else:
                # Already closed or failed to spawn; never hang caller
                with _LOCK:
                    ev = _WAITERS.get(wait_token)
                if ev is not None:
                    ev.set()
        if new_win is not None and tab_session:
            with suppress(Exception):
                new_win.created_in_session_name = tab_session
            if op == 'new_tab':
                with suppress(Exception):
                    tref = getattr(new_win, 'tabref', None)
                    new_tab_s = tref() if callable(tref) else None
                    if new_tab_s is not None:
                        new_tab_s.created_in_session_name = tab_session
        if op == 'new_tab' and title and new_win is not None:
            with suppress(Exception):
                tref = getattr(new_win, 'tabref', None)
                new_tab = tref() if callable(tref) else getattr(tm, 'active_tab', None)
                if new_tab is not None and new_tab is not tab:
                    new_tab.set_title(title)

        if op == 'split' and new_win is not None:
            edge = str(req.get('edge') or '').strip().lower()
            direction = str(req.get('dir') or req.get('direction') or '').strip().lower()
            with suppress(Exception):
                tab.set_active_window(new_win)
            if edge in ('top', 'bottom', 'left', 'right'):
                with suppress(Exception):
                    tab.layout_action('move_to_screen_edge', (edge,))
            elif direction in ('left', 'up'):
                with suppress(Exception):
                    tab.layout_action('rotate', ('180',))
            if dont_take_focus:
                with suppress(Exception):
                    tab.set_active_window(orig_win)
        elif dont_take_focus and prev_tab is not None and prev_tab is not tab:
            with suppress(Exception):
                tm.set_active_tab(prev_tab)

        with suppress(Exception):
            shpool_state.sync_tab_bar_filter(boss)
        with suppress(Exception):
            tm.mark_tab_bar_dirty()

        return {
            'ok': True,
            'window_id': getattr(new_win, 'id', None),
            'session': new_sess_name,
            'wait_token': wait_token,
        }

    return {'ok': False, 'error': f'unknown op: {op!r}'}


class _HostCtlServer:
    def __init__(self, host: str, sock_path: str) -> None:
        self.host = host
        self.sock_path = sock_path
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
        with suppress(OSError):
            if os.path.exists(self.sock_path):
                os.unlink(self.sock_path)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(self.sock_path)
            os.chmod(self.sock_path, 0o600)
            srv.listen(16)
            srv.settimeout(0.5)
        except OSError:
            with suppress(OSError):
                srv.close()
            return False
        self._sock = srv
        self._thread = threading.Thread(
            target=self._accept_loop,
            name=f'kitty-mux-ctl-{safe_host_slug(self.host)}',
            daemon=True,
        )
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        if self._sock is not None:
            with suppress(OSError):
                self._sock.close()
            self._sock = None
        with suppress(OSError):
            if os.path.exists(self.sock_path):
                os.unlink(self.sock_path)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            srv = self._sock
            if srv is None:
                break
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(
                target=self._handle_conn,
                args=(conn,),
                name=f'kitty-mux-ctl-req-{safe_host_slug(self.host)}',
                daemon=True,
            ).start()

    def _handle_conn(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(5.0)
            buf = b''
            while b'\n' not in buf and len(buf) < 65536:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
            line = buf.split(b'\n', 1)[0].decode('utf-8', errors='replace').strip()
            if not line:
                return
            try:
                req = json.loads(line)
            except Exception as err:
                self._send_json(conn, {'ok': False, 'error': f'invalid json: {err}'})
                return
            if not isinstance(req, dict):
                self._send_json(conn, {'ok': False, 'error': 'request must be a JSON object'})
                return

            boss = _BOSS_REF[0]
            if boss is None:
                self._send_json(conn, {'ok': False, 'error': 'Kitty boss not ready'})
                return

            want_wait = bool(req.get('wait'))
            wait_token = ''
            wait_ev: threading.Event | None = None
            if want_wait and str(req.get('op') or '').strip().lower() in ('overlay', 'split', 'new_tab'):
                wait_token = uuid.uuid4().hex[:12]
                req['wait_token'] = wait_token
                wait_ev = threading.Event()
                with _LOCK:
                    _WAITERS[wait_token] = wait_ev

            ok, res = _run_on_main_thread(
                boss,
                lambda b: _handle_request_on_main(b, self.host, req),
                timeout=8.0,
            )
            if not ok:
                if wait_token:
                    with _LOCK:
                        _WAITERS.pop(wait_token, None)
                self._send_json(conn, {'ok': False, 'error': str(res)})
                return

            if wait_ev is not None and isinstance(res, dict) and res.get('ok'):
                wait_timeout = float(req.get('wait_timeout') or 3600.0)
                finished = wait_ev.wait(timeout=wait_timeout)
                with _LOCK:
                    _WAITERS.pop(wait_token, None)
                    exit_code = _WAIT_RESULTS.pop(wait_token, 0)
                res['waited'] = finished
                res['exit_code'] = exit_code

            self._send_json(conn, res if isinstance(res, dict) else {'ok': True, 'result': res})
        except Exception as err:
            with suppress(OSError):
                self._send_json(conn, {'ok': False, 'error': str(err)})
        finally:
            with suppress(OSError):
                conn.close()

    @staticmethod
    def _send_json(conn: socket.socket, payload: dict[str, Any]) -> None:
        raw = (json.dumps(payload, separators=(',', ':')) + '\n').encode('utf-8')
        conn.sendall(raw)


def ensure_host_server(boss: Any, host: str) -> str:
    """Ensure a local host-scoped ctl Unix socket is listening for `host`; return its path."""
    if boss is not None:
        _BOSS_REF[0] = boss
    h = (host or 'local').strip() or 'local'
    with _LOCK:
        existing = _SERVERS.get(h)
        if existing is not None and os.path.exists(existing.sock_path):
            return existing.sock_path
        path = local_ctl_sock_path(h)
        srv = _HostCtlServer(h, path)
        if srv.start():
            _SERVERS[h] = srv
            return path
        return ''


def sync_servers_for_boss(boss: Any) -> None:
    """Ensure local ctl servers exist for `local` and all currently open remote hosts."""
    if boss is None:
        return
    _BOSS_REF[0] = boss
    _ensure_drain_timer()
    hosts: set[str] = {'local'}
    for tm in getattr(boss, 'all_tab_managers', ()) or ():
        for t in getattr(tm, 'tabs', ()) or ():
            for w in getattr(t, 'windows', ()) or ():
                if getattr(w, 'destroyed', False):
                    continue
                h = _window_host(w)
                if h and not shpool_state.is_local_host(h):
                    hosts.add(h)
    for h in hosts:
        ensure_host_server(boss, h)


def stop_all_servers() -> None:
    with _LOCK:
        items = list(_SERVERS.values())
        _SERVERS.clear()
        for ev in _WAITERS.values():
            ev.set()
        _WAITERS.clear()
    for srv in items:
        srv.stop()
