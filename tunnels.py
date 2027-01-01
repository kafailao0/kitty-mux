"""Ephemeral TTL-scoped SSH port-forwarding manager for kitty-mux.

Manages short-lived loopback-only SSH forwards initiated locally or requested by
remote hosts over their host-scoped `kmux` control socket:
  - ``to_local``  (SSH ``-L``): expose a remote loopback port to the local machine
  - ``to_remote`` (SSH ``-R``): expose an allowlisted local loopback port to a remote host

Reuses an already-live OpenSSH ``ControlMaster`` via ``ssh -O forward`` / ``-O cancel``
when present, and falls back to a standalone non-interactive ``ssh -N -o BatchMode=yes``
process otherwise. Both ends are strictly bound/targeted on ``127.0.0.1``.

Process-lifetime state lives in ``_STORE`` and survives ``importlib.reload``.
"""

from __future__ import annotations

import atexit
from collections import deque
from contextlib import suppress
import errno
import math
import os
import re
import secrets
import selectors
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any

from . import config as mux_config
from . import plugins as mux_plugins
from . import ssh_util

DIR_TO_LOCAL = 'to_local'
DIR_TO_REMOTE = 'to_remote'
VALID_DIRECTIONS = frozenset((DIR_TO_LOCAL, DIR_TO_REMOTE))

STATUS_LIVE = 'live'
STATUS_DROPPED = 'dropped'

LOOPBACK_ADDR = '127.0.0.1'
MAX_LABEL_LEN = 40
MAX_SESSION_LEN = 80
_POLL_INTERVAL_SECS = 1.0
_CM_CHECK_TIMEOUT_SECS = 1.5
_MUX_FORWARD_TIMEOUT_SECS = 8.0
_MUX_CANCEL_TIMEOUT_SECS = 2.0
_STANDALONE_STARTUP_TIMEOUT_SECS = 10.0

_CM_PID_RE = re.compile(r'pid=(\d+)')
_ALLOC_PORT_RE = re.compile(r'Allocated port\s+(\d+)\s+for\b', re.IGNORECASE)
_LOCAL_LISTEN_RE = re.compile(
    r'Local forwarding listening on\s+\S+\s+port\s+(\d+)',
    re.IGNORECASE,
)
_CTRL_CHAR_RE = re.compile(r'[\x00-\x1f\x7f-\x9f\u2028\u2029]')

_MUX_FAIL_MARKERS = (
    'forwarding request failed',
    'forward request failed',
    'remote port forwarding failed',
    'port forwarding failed',
    'cannot listen to port',
    'address already in use',
    'permission denied',
    'administratively prohibited',
)

_MUX_DEAD_MARKERS = (
    'control socket connect',
    'mux_client_hello_exchange',
    'no such file or directory',
    'connection refused',
    'not a socket',
)

_PORT_BUSY_MARKERS = (
    'address already in use',
    'cannot listen to port',
    'forwarding request failed',
    'forward request failed',
    'remote port forwarding failed',
)


class _TunnelStore:
    """Process-lifetime tunnel registry preserved across `importlib.reload`."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.tunnels: dict[str, dict[str, Any]] = {}
        self.version: int = 0
        self.last_poll_mono: float = 0.0
        self.atexit_registered: bool = False


def _migrate_store(prev: Any) -> _TunnelStore:
    fresh = _TunnelStore()
    if prev is None or not hasattr(prev, '__dict__'):
        return fresh
    prev_lock = getattr(prev, 'lock', None)
    if prev_lock is not None and hasattr(prev_lock, '__enter__'):
        with prev_lock:
            for k in list(fresh.__dict__.keys()):
                if k in prev.__dict__:
                    setattr(fresh, k, prev.__dict__[k])
    else:
        for k in list(fresh.__dict__.keys()):
            if k in prev.__dict__:
                setattr(fresh, k, prev.__dict__[k])
    return fresh


_STORE: _TunnelStore = _migrate_store(globals().get('_STORE'))
_LOCK = _STORE.lock


def _bump_locked() -> None:
    _STORE.version += 1


def _notify_dirty() -> None:
    with suppress(Exception):
        mux_plugins.mark_tab_bars_dirty()


def get_version() -> int:
    with _LOCK:
        return int(_STORE.version)


def format_duration_short(secs: int) -> str:
    """Format remaining/TTL seconds concisely (e.g. '2h', '1h30m', '12m', '45s')."""
    s = max(0, int(secs))
    if s < 60:
        return f'{s}s'
    mins, rem_s = divmod(s, 60)
    hours, rem_m = divmod(mins, 60)
    if hours > 0:
        return f'{hours}h{rem_m}m' if rem_m else f'{hours}h'
    return f'{rem_m}m' if rem_s < 30 or rem_m >= 5 else f'{rem_m}m{rem_s}s'


def _sanitize_text(raw: Any, max_len: int) -> str:
    if raw is None:
        return ''
    s = _CTRL_CHAR_RE.sub(' ', str(raw))
    s = ' '.join(s.split())
    return s[:max_len]


def _normalize_direction(raw: Any) -> str:
    s = str(raw or '').strip().lower().replace('-', '_')
    if s in ('to_local', 'local', 'expose', 'l', '-l', 'pull'):
        return DIR_TO_LOCAL
    if s in ('to_remote', 'remote', 'reverse', 'r', '-r', 'push'):
        return DIR_TO_REMOTE
    return ''


def _parse_port_arg(raw: Any, *, allow_zero: bool = False, name: str = 'port') -> int:
    if isinstance(raw, bool) or raw is None:
        raise ValueError(f'invalid {name}: {raw!r}')
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, str) and raw.strip().isdigit():
        val = int(raw.strip())
    else:
        raise ValueError(f'invalid {name}: {raw!r}')
    lo = 0 if allow_zero else 1
    if not (lo <= val <= 65535):
        raise ValueError(f'{name} out of range ({lo}..65535): {val}')
    return val


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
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


def _get_control_master_pid(host: str, timeout: float = _CM_CHECK_TIMEOUT_SECS) -> int | None:
    """Return live SSH ControlMaster PID for `host` (0 if alive with unknown PID), or None."""
    try:
        argv = ssh_util.ssh_argv(host, options=('-O', 'check'))
    except ValueError:
        return None
    try:
        res = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except Exception:
        return None
    if res.returncode != 0:
        return None
    combined = (res.stdout or '') + '\n' + (res.stderr or '')
    m = _CM_PID_RE.search(combined)
    if m:
        return int(m.group(1))
    return 0 if 'master running' in combined.lower() else None


def _parse_allocated_port(text: str) -> int | None:
    if not text:
        return None
    m = _ALLOC_PORT_RE.search(text)
    if m:
        p = int(m.group(1))
        if 1 <= p <= 65535:
            return p
    m2 = _LOCAL_LISTEN_RE.search(text)
    if m2:
        p = int(m2.group(1))
        if 1 <= p <= 65535:
            return p
    for line in text.splitlines():
        s = line.strip()
        if s.isdigit():
            p = int(s)
            if 1 <= p <= 65535:
                return p
    return None


def _summarize_ssh_error(text: str, fallback: str) -> str:
    low = (text or '').lower()
    if 'agent refused operation' in low:
        return 'SSH agent refused operation'
    if 'permission denied' in low:
        return 'permission denied (SSH auth required)'
    if 'administratively prohibited' in low:
        return 'port forwarding administratively prohibited'
    if 'remote port forwarding failed' in low:
        return 'remote port forwarding failed (port may be in use)'
    if 'address already in use' in low or 'cannot listen to port' in low:
        return 'listen port already in use'
    if 'forwarding request failed' in low or 'forward request failed' in low or 'port forwarding failed' in low:
        return 'port forwarding failed (port may be in use)'
    if 'could not resolve hostname' in low:
        return 'could not resolve hostname'
    if 'operation timed out' in low or 'connection timed out' in low:
        return 'SSH connection timed out'
    if 'connection refused' in low:
        return 'SSH connection refused'
    for line in reversed((text or '').splitlines()):
        s = line.strip()
        if s and not s.startswith('debug'):
            return s[:120]
    return fallback


def _is_local_port_free(port: int) -> bool:
    if port <= 0:
        return True
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((LOOPBACK_ADDR, port))
        return True
    except OSError as err:
        if err.errno in (errno.EADDRINUSE, errno.EACCES):
            return False
        return True
    finally:
        with suppress(OSError):
            s.close()


def _forward_spec(bind_port: int, target_port: int) -> str:
    return f'{LOOPBACK_ADDR}:{int(bind_port)}:{LOOPBACK_ADDR}:{int(target_port)}'


def _open_via_mux(
    host: str,
    ssh_flag: str,
    spec: str,
    *,
    needs_alloc: bool,
    timeout: float = _MUX_FORWARD_TIMEOUT_SECS,
) -> tuple[bool, int | None, str, bool]:
    """Attach forward via `ssh -O forward`.

    Returns `(ok, allocated_port, error_msg, master_dead)`.
    """
    argv = ssh_util.ssh_argv(
        host,
        options=('-O', 'forward', '-o', 'ExitOnForwardFailure=yes', ssh_flag, spec),
    )
    try:
        res = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return (False, None, 'timed out waiting for SSH ControlMaster', False)
    except OSError as err:
        return (False, None, f'failed to run ssh: {err}', False)

    stdout = res.stdout or ''
    stderr = res.stderr or ''
    combined = f'{stdout}\n{stderr}'
    low = combined.lower()

    if any(m in low for m in _MUX_DEAD_MARKERS):
        return (False, None, _summarize_ssh_error(combined, 'ControlMaster unavailable'), True)
    if res.returncode != 0 or any(m in low for m in _MUX_FAIL_MARKERS):
        return (False, None, _summarize_ssh_error(combined, f'ssh -O forward failed (exit {res.returncode})'), False)

    alloc_port: int | None = None
    if needs_alloc:
        alloc_port = _parse_allocated_port(stdout) or _parse_allocated_port(stderr)
        if alloc_port is None:
            return (False, None, 'SSH did not report an allocated port', False)
    return (True, alloc_port, '', False)


def _cancel_via_mux(
    host: str,
    ssh_flag: str,
    spec: str,
    timeout: float = _MUX_CANCEL_TIMEOUT_SECS,
) -> bool:
    """Best-effort cancel of a forward registered on an SSH ControlMaster."""
    try:
        argv = ssh_util.ssh_argv(host, options=('-O', 'cancel', ssh_flag, spec))
    except ValueError:
        return False
    try:
        res = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
        return res.returncode == 0
    except Exception:
        return False


def _kill_proc(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None:
        return
    if proc.poll() is not None:
        return
    with suppress(OSError):
        os.killpg(proc.pid, signal.SIGTERM)
    with suppress(OSError):
        proc.terminate()
    try:
        proc.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        with suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        with suppress(OSError):
            proc.kill()
        with suppress(Exception):
            proc.wait(timeout=0.5)


def _drain_stream_to_deque(stream: Any, tail: deque[str]) -> None:
    try:
        while True:
            raw = stream.readline()
            if not raw:
                break
            line = raw.decode('utf-8', errors='replace').rstrip('\r\n')
            if line:
                tail.append(line)
    except Exception:
        pass
    finally:
        with suppress(Exception):
            stream.close()


def _open_via_standalone(
    host: str,
    direction: str,
    ssh_flag: str,
    spec: str,
    *,
    needs_alloc: bool,
    startup_timeout: float = _STANDALONE_STARTUP_TIMEOUT_SECS,
) -> tuple[bool, subprocess.Popen[bytes] | None, deque[str], int | None, str]:
    """Start a non-interactive `ssh -N -v` forward and wait until ready or failed."""
    conn_to = max(2, min(8, int(startup_timeout)))
    argv = ssh_util.ssh_argv(
        host,
        stdin_null=True,
        options=(
            '-N',
            '-v',
            '-o', 'ControlMaster=no',
            '-o', 'ControlPath=none',
            '-o', 'ExitOnForwardFailure=yes',
            '-o', 'BatchMode=yes',
            '-o', f'ConnectTimeout={conn_to}',
            '-o', 'ServerAliveInterval=15',
            '-o', 'ServerAliveCountMax=3',
            ssh_flag,
            spec,
        ),
    )
    tail: deque[str] = deque(maxlen=25)
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as err:
        return (False, None, tail, None, f'failed to start ssh: {err}')

    stream = proc.stdout
    if stream is None:
        _kill_proc(proc)
        return (False, None, tail, None, 'failed to capture ssh output')

    sel = selectors.DefaultSelector()
    sel.register(stream, selectors.EVENT_READ)
    buf = bytearray()
    alloc_port: int | None = None
    ready = False
    fail_text = ''
    deadline = time.monotonic() + float(startup_timeout)

    def _inspect_line(line: str) -> None:
        nonlocal alloc_port, ready, fail_text
        if not line:
            return
        tail.append(line)
        low = line.lower()
        if any(m in low for m in _MUX_FAIL_MARKERS):
            fail_text = line
            return
        if alloc_port is None:
            m_a = _ALLOC_PORT_RE.search(line)
            if m_a:
                p = int(m_a.group(1))
                if 1 <= p <= 65535:
                    alloc_port = p
            elif direction == DIR_TO_LOCAL:
                m_l = _LOCAL_LISTEN_RE.search(line)
                if m_l:
                    p = int(m_l.group(1))
                    if 1 <= p <= 65535:
                        alloc_port = p
        if direction == DIR_TO_LOCAL:
            if (
                'entering interactive session' in low
                or 'local forwarding listening on' in low
            ):
                ready = True
        else:
            if (
                'remote forward success for:' in low
                or 'all remote forwarding requests processed' in low
            ):
                ready = True

    try:
        while time.monotonic() < deadline:
            remaining = max(0.05, min(0.25, deadline - time.monotonic()))
            events = sel.select(timeout=remaining)
            eof = False
            if events:
                try:
                    chunk = os.read(stream.fileno(), 4096)
                except OSError:
                    chunk = b''
                if not chunk:
                    eof = True
                else:
                    buf.extend(chunk)
                    while b'\n' in buf:
                        nl = buf.index(b'\n')
                        raw_line = bytes(buf[:nl])
                        del buf[: nl + 1]
                        _inspect_line(raw_line.decode('utf-8', errors='replace').rstrip('\r'))
            if fail_text:
                with suppress(Exception):
                    stream.close()
                _kill_proc(proc)
                return (False, None, tail, None, _summarize_ssh_error('\n'.join(tail), fail_text))
            if ready and (not needs_alloc or alloc_port is not None):
                if proc.poll() is None:
                    threading.Thread(
                        target=_drain_stream_to_deque,
                        args=(stream, tail),
                        name=f'kitty-mux-tun-drain-{proc.pid}',
                        daemon=True,
                    ).start()
                    return (True, proc, tail, alloc_port, '')
                eof = True
            if eof or proc.poll() is not None:
                if buf:
                    _inspect_line(buf.decode('utf-8', errors='replace').rstrip('\r\n'))
                    buf.clear()
                rc = proc.poll()
                with suppress(Exception):
                    stream.close()
                _kill_proc(proc)
                return (
                    False,
                    None,
                    tail,
                    None,
                    _summarize_ssh_error('\n'.join(tail), f'ssh exited (code {rc})'),
                )
    finally:
        with suppress(Exception):
            sel.close()

    with suppress(Exception):
        stream.close()
    _kill_proc(proc)
    return (False, None, tail, None, 'timed out waiting for SSH tunnel to establish')


def _remaining_secs(rec: dict[str, Any], now_wall: float, now_mono: float) -> int:
    rem_wall = float(rec.get('expires_at') or 0.0) - now_wall
    rem_mono = float(rec.get('expires_mono') or 0.0) - now_mono
    return max(0, int(math.ceil(min(rem_wall, rem_mono))))


def _is_expired(rec: dict[str, Any], now_wall: float, now_mono: float) -> bool:
    return (
        now_wall >= float(rec.get('expires_at') or 0.0)
        or now_mono >= float(rec.get('expires_mono') or 0.0)
    )


def serialize_tunnel(
    rec: dict[str, Any],
    *,
    now_wall: float | None = None,
    now_mono: float | None = None,
) -> dict[str, Any]:
    nw = time.time() if now_wall is None else now_wall
    nm = time.monotonic() if now_mono is None else now_mono
    direction = str(rec.get('direction') or DIR_TO_LOCAL)
    local_port = int(rec.get('local_port') or 0)
    remote_port = int(rec.get('remote_port') or 0)
    return {
        'id': str(rec.get('id') or ''),
        'host': str(rec.get('host') or ''),
        'direction': direction,
        'ssh_flag': '-L' if direction == DIR_TO_LOCAL else '-R',
        'local_port': local_port,
        'remote_port': remote_port,
        'url': f'http://localhost:{local_port}' if direction == DIR_TO_LOCAL and local_port > 0 else '',
        'label': str(rec.get('label') or ''),
        'caller_host': str(rec.get('caller_host') or ''),
        'caller_session': str(rec.get('caller_session') or ''),
        'created_at': float(rec.get('created_at') or 0.0),
        'expires_at': float(rec.get('expires_at') or 0.0),
        'ttl_secs': int(rec.get('ttl_secs') or 0),
        'remaining_secs': _remaining_secs(rec, nw, nm),
        'status': str(rec.get('status') or STATUS_LIVE),
        'err': str(rec.get('err') or ''),
        'via_mux': bool(rec.get('via_mux')),
    }


def _cancel_record(rec: dict[str, Any], *, timeout: float = _MUX_CANCEL_TIMEOUT_SECS) -> None:
    if rec.get('via_mux'):
        if rec.get('status') == STATUS_DROPPED:
            return
        host = str(rec.get('host') or '')
        spec = str(rec.get('spec') or '')
        direction = str(rec.get('direction') or DIR_TO_LOCAL)
        ssh_flag = '-L' if direction == DIR_TO_LOCAL else '-R'
        if host and spec:
            _cancel_via_mux(host, ssh_flag, spec, timeout=timeout)
    else:
        _kill_proc(rec.get('proc'))


def _cancel_records_async(records: list[dict[str, Any]]) -> None:
    if not records:
        return

    def _worker() -> None:
        for rec in records:
            with suppress(Exception):
                _cancel_record(rec)

    threading.Thread(target=_worker, name='kitty-mux-tun-cancel', daemon=True).start()


def _signal_wait_event(rec: dict[str, Any]) -> None:
    ev = rec.get('wait_event')
    if ev is not None:
        with suppress(Exception):
            ev.set()


def _has_conflict_locked(host: str, direction: str, bind_port: int) -> str | None:
    if bind_port <= 0:
        return None
    for rec in _STORE.tunnels.values():
        if rec.get('status') != STATUS_LIVE:
            continue
        if direction == DIR_TO_LOCAL:
            if rec.get('direction') == DIR_TO_LOCAL and int(rec.get('local_port') or 0) == bind_port:
                return f'local port {bind_port} is already forwarded by tunnel {rec.get("id")}'
        else:
            if (
                rec.get('direction') == DIR_TO_REMOTE
                and rec.get('host') == host
                and int(rec.get('remote_port') or 0) == bind_port
            ):
                return f'remote port {bind_port} on {host} is already forwarded by tunnel {rec.get("id")}'
    return None


def _check_limits_locked(host: str, tcfg: dict[str, Any]) -> str | None:
    total = len(_STORE.tunnels)
    max_total = int(tcfg['max_total'])
    if total >= max_total:
        return f'tunnel limit reached ({max_total} active total)'
    per_host = sum(1 for r in _STORE.tunnels.values() if r.get('host') == host)
    max_per_host = int(tcfg['max_per_host'])
    if per_host >= max_per_host:
        return f'tunnel limit reached for {host} ({max_per_host} active)'
    return None


def _new_tunnel_id_locked() -> str:
    for _ in range(16):
        cand = secrets.token_hex(4)
        if cand not in _STORE.tunnels:
            return cand
    return secrets.token_hex(6)


def _caller_can_access(rec: dict[str, Any], caller_host: str) -> bool:
    if ssh_util.is_local_host(caller_host) or not caller_host:
        return True
    return str(rec.get('host') or '') == str(caller_host).strip()


def _reap_expired_locked(now_wall: float, now_mono: float) -> list[dict[str, Any]]:
    expired: list[dict[str, Any]] = []
    for tid in list(_STORE.tunnels.keys()):
        rec = _STORE.tunnels[tid]
        if _is_expired(rec, now_wall, now_mono):
            expired.append(_STORE.tunnels.pop(tid))
            _signal_wait_event(rec)
    if expired:
        _bump_locked()
    return expired


def open_tunnel(
    *,
    host: str,
    direction: str,
    target_port: Any,
    bind_port: Any = None,
    ttl: Any = None,
    label: str = '',
    caller_host: str = 'local',
    caller_session: str = '',
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate policy and establish a new ephemeral loopback-only SSH tunnel.

    Returns `{'ok': True, 'tunnel': ..., '_notify': bool}` on success or
    `{'ok': False, 'error': ...}` on failure. Safe to call off the main thread.
    """
    try:
        clean_host = ssh_util.validate_host(host)
    except ValueError as err:
        return {'ok': False, 'error': str(err)}
    if ssh_util.is_local_host(clean_host):
        return {'ok': False, 'error': "cannot open an SSH tunnel to 'local'"}

    norm_dir = _normalize_direction(direction)
    if norm_dir not in VALID_DIRECTIONS:
        return {'ok': False, 'error': f'invalid tunnel direction {direction!r} (use to_local or to_remote)'}

    try:
        t_port = _parse_port_arg(target_port, allow_zero=False, name='target port')
    except ValueError as err:
        return {'ok': False, 'error': str(err)}

    bind_was_omitted = bind_port is None or (isinstance(bind_port, str) and not bind_port.strip())
    if bind_was_omitted:
        b_port = t_port
    else:
        try:
            b_port = _parse_port_arg(bind_port, allow_zero=True, name='bind port')
        except ValueError as err:
            return {'ok': False, 'error': str(err)}

    tcfg = mux_config.get_tunnels_config(cfg) if cfg is not None else mux_config.get_tunnels_config()
    eff_caller = 'local' if (not caller_host or ssh_util.is_local_host(caller_host)) else str(caller_host).strip()
    is_remote_caller = eff_caller != 'local'

    if is_remote_caller:
        if eff_caller != clean_host:
            return {'ok': False, 'error': 'remote callers may only open tunnels for their own host'}
        if not tcfg['enabled']:
            return {
                'ok': False,
                'error': 'ephemeral tunnels are disabled (set [tunnels] enabled = true in kitty_mux.toml)',
            }
        if not mux_config.is_tunnel_host_allowed(eff_caller, tcfg):
            return {
                'ok': False,
                'error': f'host {eff_caller!r} is not allowed to open tunnels (configure [tunnels] allow_hosts)',
            }
        if norm_dir == DIR_TO_LOCAL and not tcfg['allow_local_forward']:
            return {'ok': False, 'error': 'to_local (remote -> local) tunnels are disabled'}
        if norm_dir == DIR_TO_REMOTE:
            if not tcfg['allow_remote_forward']:
                return {
                    'ok': False,
                    'error': (
                        'to_remote (local -> remote) tunnels are disabled '
                        '(set allow_remote_forward = true and list ports in [tunnels].allowed_local_ports)'
                    ),
                }
            allowed_ports = tcfg['allowed_local_ports']
            if not allowed_ports:
                return {
                    'ok': False,
                    'error': (
                        'to_remote tunnels require an explicit [tunnels].allowed_local_ports '
                        'allowlist in kitty_mux.toml'
                    ),
                }
            if t_port not in allowed_ports:
                return {
                    'ok': False,
                    'error': (
                        f'local port {t_port} is not in [tunnels].allowed_local_ports '
                        f'({", ".join(str(p) for p in sorted(allowed_ports))})'
                    ),
                }

    min_port = int(tcfg['min_port'])
    blocked_local = tcfg['blocked_local_ports']
    local_side_port = b_port if norm_dir == DIR_TO_LOCAL else t_port
    if local_side_port in blocked_local and not (norm_dir == DIR_TO_LOCAL and bind_was_omitted):
        return {'ok': False, 'error': f'local port {local_side_port} is blocked by [tunnels].blocked_local_ports'}

    if is_remote_caller:
        if t_port < min_port and not (norm_dir == DIR_TO_REMOTE and t_port in tcfg['allowed_local_ports']):
            return {'ok': False, 'error': f'port {t_port} is below [tunnels].min_port ({min_port})'}
        if b_port > 0 and b_port < min_port:
            if norm_dir == DIR_TO_LOCAL and bind_was_omitted:
                b_port = 0
            else:
                return {'ok': False, 'error': f'bind port {b_port} is below [tunnels].min_port ({min_port})'}
    elif norm_dir == DIR_TO_LOCAL and bind_was_omitted and (b_port < min_port or b_port in blocked_local):
        b_port = 0

    if norm_dir == DIR_TO_LOCAL and bind_was_omitted and b_port in blocked_local:
        b_port = 0

    if ttl is None or (isinstance(ttl, str) and not ttl.strip()):
        ttl_secs = int(tcfg['default_ttl_secs'])
    else:
        try:
            ttl_secs = mux_config.parse_duration_secs(ttl)
        except ValueError as err:
            return {'ok': False, 'error': str(err)}
        if ttl_secs < mux_config.MIN_TUNNEL_TTL_SECS:
            return {'ok': False, 'error': f'ttl must be at least {mux_config.MIN_TUNNEL_TTL_SECS}s'}
        if ttl_secs > int(tcfg['max_ttl_secs']):
            return {
                'ok': False,
                'error': (
                    f'ttl {format_duration_short(ttl_secs)} exceeds '
                    f'[tunnels].max_ttl ({format_duration_short(int(tcfg["max_ttl_secs"]))})'
                ),
            }

    clean_label = _sanitize_text(label, MAX_LABEL_LEN)
    clean_session = _sanitize_text(caller_session, MAX_SESSION_LEN)
    ssh_flag = '-L' if norm_dir == DIR_TO_LOCAL else '-R'

    now_wall = time.time()
    now_mono = time.monotonic()
    with _LOCK:
        expired = _reap_expired_locked(now_wall, now_mono)
        limit_err = _check_limits_locked(clean_host, tcfg)
        if not limit_err:
            conflict_err = _has_conflict_locked(clean_host, norm_dir, b_port)
        else:
            conflict_err = None
    _cancel_records_async(expired)
    if expired:
        _notify_dirty()
    if limit_err:
        return {'ok': False, 'error': limit_err}
    if conflict_err:
        if norm_dir == DIR_TO_LOCAL and bind_was_omitted:
            b_port = 0
        else:
            return {'ok': False, 'error': conflict_err}

    if norm_dir == DIR_TO_LOCAL and b_port > 0 and not _is_local_port_free(b_port):
        if bind_was_omitted:
            b_port = 0
        else:
            return {'ok': False, 'error': f'local port {b_port} is already in use'}

    allow_auto_retry_zero = (norm_dir == DIR_TO_LOCAL and bind_was_omitted and b_port > 0)

    def _establish(req_bind_port: int) -> tuple[bool, int, bool, int | None, subprocess.Popen[bytes] | None, deque[str], str]:
        spec = _forward_spec(req_bind_port, t_port)
        needs_alloc = req_bind_port == 0
        cm_pid = _get_control_master_pid(clean_host)
        if cm_pid is not None:
            ok, alloc_p, err_msg, dead = _open_via_mux(
                clean_host,
                ssh_flag,
                spec,
                needs_alloc=needs_alloc,
            )
            if ok:
                resolved_p = alloc_p if needs_alloc else req_bind_port
                assert resolved_p is not None
                return (True, resolved_p, True, cm_pid, None, deque(maxlen=1), '')
            if not dead:
                return (False, 0, False, None, None, deque(maxlen=1), err_msg)
        ok_s, proc_s, tail_s, alloc_s, err_s = _open_via_standalone(
            clean_host,
            norm_dir,
            ssh_flag,
            spec,
            needs_alloc=needs_alloc,
        )
        if ok_s:
            resolved_p = alloc_s if needs_alloc else req_bind_port
            assert resolved_p is not None
            return (True, resolved_p, False, None, proc_s, tail_s, '')
        return (False, 0, False, None, None, tail_s, err_s)

    ok_open, resolved_bind, via_mux, cm_pid, proc, tail, err_msg = _establish(b_port)
    if not ok_open and allow_auto_retry_zero:
        low_err = err_msg.lower()
        if any(m in low_err for m in _PORT_BUSY_MARKERS):
            ok_open, resolved_bind, via_mux, cm_pid, proc, tail, err_msg = _establish(0)
    if not ok_open:
        return {'ok': False, 'error': err_msg or 'failed to open SSH tunnel'}

    local_port = resolved_bind if norm_dir == DIR_TO_LOCAL else t_port
    remote_port = t_port if norm_dir == DIR_TO_LOCAL else resolved_bind
    final_spec = _forward_spec(resolved_bind, t_port)

    created_wall = time.time()
    created_mono = time.monotonic()
    rec: dict[str, Any] = {
        'id': '',
        'host': clean_host,
        'direction': norm_dir,
        'local_port': local_port,
        'remote_port': remote_port,
        'spec': final_spec,
        'label': clean_label,
        'caller_host': eff_caller,
        'caller_session': clean_session,
        'created_at': created_wall,
        'created_mono': created_mono,
        'ttl_secs': ttl_secs,
        'expires_at': created_wall + ttl_secs,
        'expires_mono': created_mono + ttl_secs,
        'status': STATUS_LIVE,
        'err': '',
        'via_mux': via_mux,
        'cm_pid': cm_pid,
        'proc': proc,
        'tail': tail,
        'wait_event': threading.Event(),
    }

    with _LOCK:
        limit_err2 = _check_limits_locked(clean_host, tcfg)
        conflict_err2 = None if limit_err2 else _has_conflict_locked(clean_host, norm_dir, resolved_bind)
        if limit_err2 or conflict_err2:
            race_err = limit_err2 or conflict_err2 or 'tunnel conflict'
        else:
            tid = _new_tunnel_id_locked()
            rec['id'] = tid
            _STORE.tunnels[tid] = rec
            _bump_locked()
            snap = serialize_tunnel(rec, now_wall=created_wall, now_mono=created_mono)
            race_err = ''

    if race_err:
        _cancel_records_async([rec])
        return {'ok': False, 'error': race_err}

    _notify_dirty()
    return {
        'ok': True,
        'tunnel': snap,
        '_notify': bool(is_remote_caller and tcfg['notify']),
    }


def get_wait_event(tunnel_id: str) -> threading.Event | None:
    tid = str(tunnel_id or '').strip()
    if not tid:
        return None
    with _LOCK:
        rec = _STORE.tunnels.get(tid)
        if rec is None:
            return None
        return rec.get('wait_event')


def get_tunnel(tunnel_id: str, *, caller_host: str = 'local') -> dict[str, Any] | None:
    tid = str(tunnel_id or '').strip()
    if not tid:
        return None
    with _LOCK:
        rec = _STORE.tunnels.get(tid)
        if rec is None or not _caller_can_access(rec, caller_host):
            return None
        return serialize_tunnel(rec)


def snapshot(*, caller_host: str = 'local', host: str | None = None) -> list[dict[str, Any]]:
    """Return sorted serialized tunnel dicts visible to `caller_host`."""
    filter_host = (host or '').strip()
    now_wall = time.time()
    now_mono = time.monotonic()
    with _LOCK:
        expired = _reap_expired_locked(now_wall, now_mono)
        items: list[dict[str, Any]] = []
        for rec in _STORE.tunnels.values():
            if not _caller_can_access(rec, caller_host):
                continue
            if filter_host and str(rec.get('host') or '') != filter_host:
                continue
            items.append(serialize_tunnel(rec, now_wall=now_wall, now_mono=now_mono))
    _cancel_records_async(expired)
    if expired:
        _notify_dirty()
    items.sort(key=lambda t: (t['host'], t['created_at'], t['id']))
    return items


def list_tunnels(*, caller_host: str = 'local', host: str | None = None) -> dict[str, Any]:
    return {'ok': True, 'tunnels': snapshot(caller_host=caller_host, host=host)}


def close_tunnel(tunnel_id: str, *, caller_host: str = 'local') -> dict[str, Any]:
    tid = str(tunnel_id or '').strip()
    if not tid:
        return {'ok': False, 'error': 'missing tunnel id'}
    with _LOCK:
        rec = _STORE.tunnels.get(tid)
        if rec is None or not _caller_can_access(rec, caller_host):
            return {'ok': False, 'error': f'tunnel {tid!r} not found'}
        _STORE.tunnels.pop(tid, None)
        _signal_wait_event(rec)
        _bump_locked()
        snap = serialize_tunnel(rec)
    _cancel_record(rec)
    _notify_dirty()
    return {'ok': True, 'closed': snap}


def close_all_tunnels(*, caller_host: str = 'local', host: str | None = None) -> dict[str, Any]:
    filter_host = (host or '').strip()
    removed: list[dict[str, Any]] = []
    closed_snaps: list[dict[str, Any]] = []
    with _LOCK:
        for tid in list(_STORE.tunnels.keys()):
            rec = _STORE.tunnels[tid]
            if not _caller_can_access(rec, caller_host):
                continue
            if filter_host and str(rec.get('host') or '') != filter_host:
                continue
            _STORE.tunnels.pop(tid, None)
            _signal_wait_event(rec)
            removed.append(rec)
            closed_snaps.append(serialize_tunnel(rec))
        if removed:
            _bump_locked()
    _cancel_records_parallel(removed, timeout=_MUX_CANCEL_TIMEOUT_SECS)
    if removed:
        _notify_dirty()
    return {'ok': True, 'count': len(removed), 'closed': closed_snaps}


def extend_tunnel(
    tunnel_id: str,
    *,
    caller_host: str = 'local',
    ttl: Any = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Extend a live tunnel's remaining TTL by `ttl` (default `default_ttl`), capped at `max_ttl`."""
    tid = str(tunnel_id or '').strip()
    if not tid:
        return {'ok': False, 'error': 'missing tunnel id'}
    tcfg = mux_config.get_tunnels_config(cfg) if cfg is not None else mux_config.get_tunnels_config()
    if ttl is None or (isinstance(ttl, str) and not ttl.strip()):
        add_secs = int(tcfg['default_ttl_secs'])
    else:
        try:
            add_secs = mux_config.parse_duration_secs(ttl)
        except ValueError as err:
            return {'ok': False, 'error': str(err)}
        if add_secs < mux_config.MIN_TUNNEL_TTL_SECS:
            return {'ok': False, 'error': f'ttl must be at least {mux_config.MIN_TUNNEL_TTL_SECS}s'}

    max_ttl = int(tcfg['max_ttl_secs'])
    now_wall = time.time()
    now_mono = time.monotonic()
    with _LOCK:
        expired = _reap_expired_locked(now_wall, now_mono)
        rec = _STORE.tunnels.get(tid)
        if rec is None or not _caller_can_access(rec, caller_host):
            snap = None
            err = f'tunnel {tid!r} not found'
        elif rec.get('status') != STATUS_LIVE:
            snap = None
            err = f'cannot extend dropped tunnel {tid!r}; open a new one'
        else:
            cur_rem = _remaining_secs(rec, now_wall, now_mono)
            new_rem = min(max_ttl, cur_rem + add_secs)
            rec['expires_at'] = now_wall + new_rem
            rec['expires_mono'] = now_mono + new_rem
            rec['ttl_secs'] = new_rem
            _bump_locked()
            snap = serialize_tunnel(rec, now_wall=now_wall, now_mono=now_mono)
            err = ''
    _cancel_records_async(expired)
    if expired or snap is not None:
        _notify_dirty()
    if snap is None:
        return {'ok': False, 'error': err}
    return {'ok': True, 'tunnel': snap}


def reap_and_poll(*, force: bool = False) -> bool:
    """Expire overdue tunnels and detect dropped ControlMasters / ssh processes.

    Returns True if tunnel state changed. Never performs blocking subprocess I/O on
    the caller thread (expired forwards are cancelled asynchronously).
    """
    now_mono = time.monotonic()
    now_wall = time.time()
    with _LOCK:
        if not _STORE.tunnels:
            return False
        if not force and (now_mono - _STORE.last_poll_mono) < _POLL_INTERVAL_SECS:
            return False
        _STORE.last_poll_mono = now_mono
        expired = _reap_expired_locked(now_wall, now_mono)
        changed = bool(expired)
        for rec in _STORE.tunnels.values():
            if rec.get('status') != STATUS_LIVE:
                continue
            if rec.get('via_mux'):
                cm_pid = rec.get('cm_pid')
                if isinstance(cm_pid, int) and cm_pid > 0 and not _pid_alive(cm_pid):
                    rec['status'] = STATUS_DROPPED
                    rec['err'] = 'SSH ControlMaster exited'
                    _signal_wait_event(rec)
                    _bump_locked()
                    changed = True
            else:
                proc = rec.get('proc')
                if proc is not None:
                    rc = proc.poll()
                    if rc is not None:
                        tail = rec.get('tail')
                        text = '\n'.join(tail) if tail else ''
                        rec['status'] = STATUS_DROPPED
                        rec['err'] = _summarize_ssh_error(text, f'ssh exited (code {rc})')
                        rec['proc'] = None
                        _signal_wait_event(rec)
                        _bump_locked()
                        changed = True
    _cancel_records_async(expired)
    if changed:
        _notify_dirty()
    return changed


def _cancel_records_parallel(records: list[dict[str, Any]], *, timeout: float = 2.0) -> None:
    if not records:
        return
    if len(records) == 1:
        with suppress(Exception):
            _cancel_record(records[0], timeout=timeout)
        return
    threads: list[threading.Thread] = []
    for rec in records:
        t = threading.Thread(
            target=lambda r=rec: _cancel_record(r, timeout=timeout),
            name='kitty-mux-tun-shutdown',
            daemon=True,
        )
        t.start()
        threads.append(t)
    deadline = time.monotonic() + float(timeout) + 0.3
    for t in threads:
        rem = max(0.05, deadline - time.monotonic())
        t.join(timeout=rem)


def shutdown_all(*, timeout: float = 2.0) -> int:
    """Cancel and remove all tracked ephemeral tunnels (called on Kitty quit / exit)."""
    with _LOCK:
        records = list(_STORE.tunnels.values())
        _STORE.tunnels.clear()
        for rec in records:
            _signal_wait_event(rec)
        if records:
            _bump_locked()
    _cancel_records_parallel(records, timeout=timeout)
    return len(records)


def _atexit_shutdown() -> None:
    mod = sys.modules.get('kitty_mux.tunnels')
    fn = getattr(mod, 'shutdown_all', None) if mod is not None else None
    with suppress(Exception):
        if callable(fn):
            fn(timeout=1.5)
        else:
            shutdown_all(timeout=1.5)


with _LOCK:
    if not _STORE.atexit_registered:
        _STORE.atexit_registered = True
        atexit.register(_atexit_shutdown)
