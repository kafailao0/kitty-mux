"""Centralized SSH binary resolution, host validation, argv construction, and ControlMaster helpers.

All subprocess invocations of `ssh` in kitty-mux MUST go through `ssh_argv()` so
that:
  1. Hostnames are validated against `HOST_RE` via `fullmatch` (no leading `-`,
     no control chars, no whitespace, no option injection).
  2. `--` is always emitted immediately before the destination host.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
import errno
import fcntl
import fnmatch
import glob
import ipaddress
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Sequence

LOCAL_HOST_ALIAS = 'local'

# Strictly allow safe SSH host aliases / user@host / IPv6 literals without
# leading '-', whitespace, slashes, or control characters.
HOST_RE = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.@:%+-]{0,254}')

# Characters that are strictly literal across POSIX shells (sh/dash/bash/zsh)
# and `fish` when unquoted (excluding leading '=' for zsh EQUALS expansion and
# '%' for legacy fish job expansion).
_PORTABLE_ARG_SAFE_RE = re.compile(r'[A-Za-z0-9_@+:.,/-][A-Za-z0-9_@+=:,./-]*')
_PORTABLE_ARG_SPLIT_RE = re.compile(r"(['\\])")

_SSH_BIN_LOCK = threading.Lock()
_SSH_BIN_CACHE_KEY: tuple[str, str, float] | None = None
_SSH_BIN_CACHE_VAL: str = ''


def is_local_host(host: str | None) -> bool:
    """Return True if `host` refers to the local machine alias."""
    return bool(host and host.strip().lower() == LOCAL_HOST_ALIAS)


def quote_remote_arg(value: str) -> str:
    """Quote a single remote shell argument identically for POSIX shells and `fish`.

    Unlike POSIX `sh` (where `shlex.quote` is exact), `fish` interprets `\\'`
    and `\\\\` as escapes inside single quotes, breaking quote parity on `\\'`
    and collapsing `\\\\`. Emitting `'` as `"'"` and `\\` as `"\\\\"` outside
    single quotes keeps the decoded word identical across `sh`, `dash`, `bash`,
    `zsh`, `fish`, and Python's `shlex.split`.
    """
    if not value:
        return "''"
    if _PORTABLE_ARG_SAFE_RE.fullmatch(value):
        return value
    parts: list[str] = []
    for chunk in _PORTABLE_ARG_SPLIT_RE.split(value):
        if not chunk:
            continue
        if chunk == "'":
            parts.append('"\'"')
        elif chunk == '\\':
            parts.append('"\\\\"')
        else:
            parts.append(f"'{chunk}'")
    return ''.join(parts)


def _has_control_or_line_break(text: str) -> bool:
    return any(
        ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F or ch in ('\u2028', '\u2029')
        for ch in text
    )


def validate_host(host: str | None) -> str:
    """Validate and return a normalized SSH host string, or raise `ValueError`."""
    if not isinstance(host, str):
        raise ValueError('host must be a string')
    if _has_control_or_line_break(host):
        raise ValueError(f'invalid SSH host (control char): {host!r}')
    h = host.strip()
    if not h:
        raise ValueError('host must not be empty')
    if HOST_RE.fullmatch(h) is None:
        raise ValueError(f'invalid SSH host: {h!r}')
    if '..' in h:
        raise ValueError(f'invalid SSH host (path traversal): {h!r}')
    return h


def is_valid_host(host: str | None) -> bool:
    """Return True iff `host` passes `validate_host()`."""
    try:
        validate_host(host)
        return True
    except ValueError:
        return False


def get_ssh_bin(force: bool = False) -> str:
    """Resolve and cache the `ssh` executable.

    Precedence:
      1. `KITTY_MUX_SSH_BIN` environment variable
      2. `[ssh].ssh_bin` in `~/.config/kitty/kitty_mux.toml`
      3. On macOS, `/usr/local/bin/ssh` if present and executable (GUI Kitty often
         launches with minimal PATH lacking `/usr/local/bin`)
      4. `shutil.which('ssh') or 'ssh'`
    """
    global _SSH_BIN_CACHE_KEY, _SSH_BIN_CACHE_VAL
    env_bin = os.environ.get('KITTY_MUX_SSH_BIN', '').strip()
    cfg_path = ''
    cfg_mtime = -1.0
    with suppress(Exception):
        from . import config as mux_config
        cfg_path = mux_config.get_config_path()
        with suppress(OSError):
            cfg_mtime = os.path.getmtime(cfg_path)

    cache_key = (env_bin, cfg_path, cfg_mtime)
    with _SSH_BIN_LOCK:
        if not force and _SSH_BIN_CACHE_KEY == cache_key and _SSH_BIN_CACHE_VAL:
            return _SSH_BIN_CACHE_VAL

    resolved = ''
    if env_bin:
        resolved = os.path.expanduser(env_bin)
    else:
        with suppress(Exception):
            from . import config as mux_config
            cfg_bin = str(((mux_config.load_config().get('ssh') or {}).get('ssh_bin') or '')).strip()
            if cfg_bin:
                resolved = os.path.expanduser(cfg_bin)
    if not resolved:
        if sys.platform == 'darwin' and os.path.exists('/usr/local/bin/ssh') and os.access('/usr/local/bin/ssh', os.X_OK):
            resolved = '/usr/local/bin/ssh'
        else:
            resolved = shutil.which('ssh') or 'ssh'

    with _SSH_BIN_LOCK:
        _SSH_BIN_CACHE_KEY = cache_key
        _SSH_BIN_CACHE_VAL = resolved
    return resolved


def clear_ssh_bin_cache() -> None:
    global _SSH_BIN_CACHE_KEY, _SSH_BIN_CACHE_VAL
    with _SSH_BIN_LOCK:
        _SSH_BIN_CACHE_KEY = None
        _SSH_BIN_CACHE_VAL = ''


SSH_BIN = get_ssh_bin()


def host_slug(host: str) -> str:
    """Return a filesystem-safe slug for a validated host string."""
    h = validate_host(host)
    return re.sub(r'[^A-Za-z0-9._-]+', '_', h) or 'host'


_FALSE_BIN_CACHE: str = ''


def _find_false_bin() -> str:
    global _FALSE_BIN_CACHE
    if _FALSE_BIN_CACHE:
        return _FALSE_BIN_CACHE
    for cand in ('/usr/bin/false', '/bin/false'):
        if os.path.exists(cand) and os.access(cand, os.X_OK):
            _FALSE_BIN_CACHE = cand
            return cand
    _FALSE_BIN_CACHE = shutil.which('false') or '/usr/bin/false'
    return _FALSE_BIN_CACHE


def ssh_argv(
    host: str,
    *remote_args: str,
    ssh_bin: str | None = None,
    options: Sequence[str] = (),
    batch_mode: bool = False,
    connect_timeout: int | None = None,
    control_master_no: bool = False,
    mux_only: bool = False,
    stdin_null: bool = False,
    disable_tty: bool = False,
    force_tty: bool = False,
) -> list[str]:
    """Build a safe `ssh` argv list with host validation and `--` separator.

    When ``mux_only=True``, emits ``-o ControlMaster=no -o ProxyCommand=/usr/bin/false``
    so OpenSSH strictly reuses an already-live ControlMaster socket and fails fast
    without network I/O or security-key prompts if the master dies in a TOCTOU race.
    """
    valid_host = validate_host(host)
    if is_local_host(valid_host):
        raise ValueError('ssh_argv() cannot target local host alias')
    argv: list[str] = [ssh_bin or get_ssh_bin()]
    if stdin_null:
        argv.append('-n')
    if disable_tty:
        argv.append('-T')
    elif force_tty:
        argv.append('-t')
    if mux_only:
        argv.extend(['-o', 'ControlMaster=no', '-o', f'ProxyCommand={_find_false_bin()}'])
    elif control_master_no:
        argv.extend(['-o', 'ControlMaster=no'])
    if batch_mode:
        argv.extend(['-o', 'BatchMode=yes'])
    if connect_timeout is not None:
        argv.extend(['-o', f'ConnectTimeout={int(connect_timeout)}'])
    if options:
        argv.extend(str(o) for o in options)
    argv.append('--')
    argv.append(valid_host)
    if remote_args:
        argv.extend(str(a) for a in remote_args)
    return argv


def _parse_ssh_config_file(path: str, hosts: set[str], visited: set[str]) -> None:
    real = os.path.realpath(path)
    if real in visited:
        return
    visited.add(real)
    ssh_dir = os.path.expanduser('~/.ssh')
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            lines = f.readlines()
    except OSError:
        return
    for line in lines:
        s = line.strip()
        if not s or s.startswith('#'):
            continue
        parts = s.split()
        if len(parts) < 2:
            continue
        key = parts[0].lower()
        if key == 'include':
            for raw_pat in parts[1:]:
                pat = os.path.expanduser(raw_pat.strip('"').strip("'"))
                if not os.path.isabs(pat):
                    pat = os.path.join(ssh_dir, pat)
                for matched in sorted(glob.glob(pat)):
                    if os.path.isfile(matched):
                        _parse_ssh_config_file(matched, hosts, visited)
        elif key == 'host':
            for h in parts[1:]:
                h = h.strip('"').strip("'")
                if h and '*' not in h and '?' not in h and not h.startswith('!') and is_valid_host(h):
                    hosts.add(h)


def parse_ssh_config_hosts(config_path: str | None = None) -> set[str]:
    """Return concrete `Host` entries from `~/.ssh/config` (following `Include`)."""
    hosts: set[str] = set()
    path = config_path or os.path.expanduser('~/.ssh/config')
    _parse_ssh_config_file(path, hosts, set())
    return hosts


def is_control_master_alive(host: str, timeout: float = 1.0, ssh_bin: str | None = None) -> bool:
    """Check whether an SSH ControlMaster socket is alive for `host` (zero network I/O)."""
    if not host:
        return False
    if is_local_host(host):
        from . import zmx
        return bool(zmx.find_local_zmx())
    try:
        argv = ssh_argv(host, ssh_bin=ssh_bin, options=('-O', 'check'))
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


def is_host_connected(host: str, timeout: float = 1.0, ssh_bin: str | None = None) -> bool:
    """Return True if `host` is reachable via an active `mux_bridge` tunnel OR ControlMaster.

    Checks `mux_bridge` first (zero `ssh -O check` subprocess spawn when a mux tunnel is live),
    and falls back to `is_control_master_alive(host)` otherwise. Never wakes sleeping hosts.
    """
    if not host:
        return False
    if is_local_host(host):
        return is_control_master_alive(host, timeout=timeout, ssh_bin=ssh_bin)
    if not is_valid_host(host):
        return False
    from . import mux_bridge
    if mux_bridge.is_host_tunnel_connected(host):
        return True
    return is_control_master_alive(host, timeout=timeout, ssh_bin=ssh_bin)


@dataclass(frozen=True)
class RemoteCmdResult:
    returncode: int
    stdout: str = ''
    stderr: str = ''
    transport: str = 'ssh'  # 'mux' | 'ssh' | 'offline'
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def run_remote_cmd(
    host: str,
    cmd: str | Sequence[str],
    *,
    input_text: str | None = None,
    timeout: float = 5.0,
    mux_only: bool = True,
    batch_mode: bool = True,
    connect_timeout: int = 2,
    ssh_bin: str | None = None,
    bridge_sock: str | None = None,
) -> RemoteCmdResult:
    """Run a control-plane command on `host`, preferring an active `mux_bridge` RPC tunnel.

    Strictly passive: if `mux_bridge` holds a live connected tunnel advertising `rpc`,
    executes via `MSG_RPC_REQ` (`exec`) with zero SSH subprocess spawns. Otherwise falls
    back transparently to `ssh_argv()` + `subprocess.run()` (respecting `mux_only` so
    sleeping hosts are never woken).
    """
    if not host or is_local_host(host):
        return RemoteCmdResult(returncode=2, stderr='invalid remote host', transport='offline')
    try:
        clean_host = validate_host(host)
    except ValueError as err:
        return RemoteCmdResult(returncode=2, stderr=str(err), transport='offline')

    from . import mux_bridge

    params: dict[str, object] = {'timeout_ms': max(100, int(float(timeout) * 1000))}
    if isinstance(cmd, str):
        if not cmd:
            return RemoteCmdResult(returncode=2, stderr='empty command', transport='offline')
        params['cmd'] = cmd
        # Match kmux-relay's `/bin/sh -c` execution semantics when falling back to SSH
        # so POSIX snippets still run on hosts whose login shell is non-POSIX (e.g. fish).
        ssh_remote_cmd = f'sh -c {quote_remote_arg(cmd)}'
    else:
        argv_list = [str(a) for a in cmd]
        if not argv_list or not argv_list[0]:
            return RemoteCmdResult(returncode=2, stderr='empty argv', transport='offline')
        params['argv'] = argv_list
        ssh_remote_cmd = ' '.join(quote_remote_arg(a) for a in argv_list)
    if input_text is not None:
        params['stdin'] = input_text

    ok_rpc, res_rpc, err_rpc = mux_bridge.rpc_call(
        clean_host,
        'exec',
        params,
        timeout=timeout,
        sock_path=bridge_sock,
        require_cached_tunnel=True,
    )
    if ok_rpc and isinstance(res_rpc, dict):
        return RemoteCmdResult(
            returncode=int(res_rpc.get('exit_code', 1)),
            stdout=str(res_rpc.get('stdout') or ''),
            stderr=str(res_rpc.get('stderr') or ''),
            transport='mux',
            timed_out=bool(res_rpc.get('timed_out')),
        )
    if not ok_rpc and err_rpc == 'rpc_timeout':
        return RemoteCmdResult(
            returncode=124,
            stdout='',
            stderr='rpc timeout',
            transport='mux',
            timed_out=True,
        )
    if not ok_rpc and err_rpc and err_rpc not in mux_bridge.RPC_FALLBACK_ERRORS:
        return RemoteCmdResult(returncode=1, stdout='', stderr=err_rpc, transport='mux')

    # Fallback to legacy SSH path
    if mux_only and not is_control_master_alive(clean_host, ssh_bin=ssh_bin):
        return RemoteCmdResult(returncode=255, stderr='control master offline', transport='offline')

    try:
        argv = ssh_argv(
            clean_host,
            ssh_remote_cmd,
            ssh_bin=ssh_bin,
            stdin_null=(input_text is None),
            disable_tty=True,
            mux_only=mux_only,
            batch_mode=batch_mode,
            connect_timeout=connect_timeout,
        )
    except ValueError as err:
        return RemoteCmdResult(returncode=2, stderr=str(err), transport='offline')

    try:
        res = subprocess.run(
            argv,
            input=input_text,
            stdin=(subprocess.DEVNULL if input_text is None else None),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return RemoteCmdResult(
            returncode=res.returncode,
            stdout=res.stdout or '',
            stderr=res.stderr or '',
            transport='ssh',
        )
    except subprocess.TimeoutExpired as exc:
        return RemoteCmdResult(
            returncode=124,
            stdout=(exc.stdout.decode('utf-8', 'replace') if isinstance(exc.stdout, bytes) else (exc.stdout or '')),
            stderr='ssh timeout',
            transport='ssh',
            timed_out=True,
        )
    except Exception as err:
        return RemoteCmdResult(returncode=255, stderr=str(err), transport='ssh')


def get_control_master_config(
    host: str,
    *,
    ssh_bin: str | None = None,
    timeout: float = 1.5,
) -> dict[str, object]:
    """Query effective OpenSSH ControlMaster settings for `host` via `ssh -G` (no network I/O)."""
    empty: dict[str, object] = {
        'ok': False,
        'enabled': False,
        'control_master': '',
        'control_path': '',
        'control_persist': '',
        'has_persist': False,
    }
    if not host or is_local_host(host):
        return empty
    try:
        argv = ssh_argv(host, ssh_bin=ssh_bin, options=('-G',))
    except ValueError:
        return empty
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
        return empty
    if res.returncode != 0 or not res.stdout:
        return empty

    cm = ''
    cp = ''
    persist = ''
    for raw_line in res.stdout.splitlines():
        parts = raw_line.strip().split(None, 1)
        if len(parts) < 2:
            continue
        k = parts[0].lower()
        v = parts[1].strip()
        if k == 'controlmaster':
            cm = v.lower()
        elif k == 'controlpath':
            cp = v
        elif k == 'controlpersist':
            persist = v.lower()

    cp_clean = '' if cp.lower() in ('', 'none') else os.path.expanduser(cp)
    enabled = (cm not in ('', 'no', 'false')) and bool(cp_clean)
    has_persist = persist not in ('', 'no', 'false', '0')
    return {
        'ok': True,
        'enabled': enabled,
        'control_master': cm,
        'control_path': cp_clean,
        'control_persist': persist,
        'has_persist': has_persist,
    }


def unlink_dead_unix_socket(sock_path: str) -> bool:
    """Safely unlink `sock_path` only if it is a confirmed-dead Unix domain socket.

    Verifies `S_ISSOCK` before probing and unlinks ONLY on `ECONNREFUSED`/`ENOENT`
    (never on timeout so busy live ControlMasters are never dropped).
    """
    if not sock_path:
        return False
    try:
        st = os.lstat(sock_path)
    except OSError:
        return False
    if not stat.S_ISSOCK(st.st_mode):
        return False
    dead = False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(0.3)
            s.connect(sock_path)
    except OSError as err:
        if err.errno in (errno.ECONNREFUSED, errno.ENOENT):
            dead = True
    if dead:
        with suppress(OSError):
            os.unlink(sock_path)
            return True
    return False


def unlink_dead_cm_sockets(ssh_dir: str | None = None) -> list[str]:
    """Remove only confirmed-dead Unix domain sockets matching `~/.ssh/cm-*`."""
    target_dir = ssh_dir or os.path.expanduser('~/.ssh')
    removed: list[str] = []
    try:
        entries = os.listdir(target_dir)
    except OSError:
        return removed
    for entry in entries:
        if not entry.startswith('cm-'):
            continue
        full = os.path.join(target_dir, entry)
        if unlink_dead_unix_socket(full):
            removed.append(entry)
    return removed


def reset_ssh_control_masters(
    hosts: set[str] | None = None,
    *,
    include_all_config_hosts: bool = False,
    ssh_bin: str | None = None,
) -> list[str]:
    """Close SSH ControlMaster sockets for `hosts` (or all configured hosts when requested)."""
    if hosts is None or include_all_config_hosts:
        targets = set(hosts or ()) | parse_ssh_config_hosts()
    else:
        targets = set(hosts)

    closed: list[str] = []
    for host in sorted(targets):
        if not host or is_local_host(host) or not is_valid_host(host):
            continue
        try:
            argv = ssh_argv(host, ssh_bin=ssh_bin, options=('-O', 'exit'))
            res = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
                check=False,
            )
            if res.returncode == 0:
                closed.append(host)
        except Exception:
            pass

    if hosts is None or include_all_config_hosts:
        closed.extend(unlink_dead_cm_sockets())
    return closed


_CM_CFG_CACHE: dict[tuple[str, str], dict[str, object]] = {}
_CM_CFG_LOCK = threading.Lock()
_LAST_BOOTSTRAP_ERR: dict[str, tuple[float, str]] = {}
_BOOTSTRAP_ERR_LOCK = threading.Lock()

_LOG_PREFIX_RE = re.compile(r'^[IWEF]\d{4}\s+\d{2}:\d{2}:\d{2}\.\d+\s+\d+\s+[^:\s]+:\d+\]\s*')
_SSH_ERROR_PRIORITY_TOKENS = (
    'authentication failed',
    'permission denied',
    'unauthorized',
    'certificate',
    'sso',
    'could not resolve',
    'connection timed out',
    'operation timed out',
    'connection refused',
    'no route to host',
    'network is unreachable',
    'host key verification failed',
    'no such file or directory',
)

_AUTH_FAIL_RE = re.compile(
    r'(?i)(?:'
    r'permission denied'
    r'|certificate invalid|cert(?:ificate)?\s+expired'
    r'|authentication fail(?:ed|ure)'
    r'|unauthorized|\bsso\b'
    r'|host key verification failed'
    r'|no more authentication methods'
    r'|too many authentication failures'
    r'|unknown error[:\s]+-?65535'
    r'|sign_and_send_pubkey[^\n]*fail'
    r'|sk_sign failed'
    r'|touch[^\n]*security key'
    r'|passphrase'
    r')'
)


def is_auth_failure(detail: str) -> bool:
    """Return True if an SSH stderr message indicates a non-interactive auth/cert failure."""
    return bool(detail and _AUTH_FAIL_RE.search(detail))


def _extract_concise_ssh_error(stderr_text: str, *, max_len: int = 180) -> str:
    """Extract the most actionable single-line error from SSH/ProxyCommand stderr."""
    if not stderr_text:
        return ''
    candidates: list[str] = []
    for raw_line in stderr_text.splitlines():
        line = _LOG_PREFIX_RE.sub('', raw_line.replace('\r', '').strip()).strip()
        if not line:
            continue
        low = line.lower()
        if low.startswith(('debug1:', 'debug2:', 'debug3:', 'warning: permanently added')):
            continue
        candidates.append(line)
    if not candidates:
        return ''

    chosen = ''
    for line in candidates:
        low = line.lower()
        if any(tok in low for tok in _SSH_ERROR_PRIORITY_TOKENS):
            chosen = line
            break
    if not chosen:
        for line in candidates:
            low = line.lower()
            if 'connection closed by unknown' not in low and 'kex_exchange_identification' not in low:
                chosen = line
                break
    if not chosen:
        chosen = candidates[0]

    clean = ''.join(ch if (ord(ch) >= 0x20 and ch != '\x7f') else ' ' for ch in chosen)
    clean = ' '.join(clean.split())
    if len(clean) > max_len:
        clean = clean[: max_len - 1].rstrip() + '…'
    return clean


def _record_bootstrap_error(host: str, err: str, *, ts: float | None = None) -> None:
    if not host:
        return
    clean = _extract_concise_ssh_error(err)
    with _BOOTSTRAP_ERR_LOCK:
        if clean:
            _LAST_BOOTSTRAP_ERR[host] = (time.time() if ts is None else float(ts), clean)
        else:
            _LAST_BOOTSTRAP_ERR.pop(host, None)


def get_last_bootstrap_error(host: str, *, max_age: float = 15.0) -> str:
    """Return the most recent concise SSH ControlMaster bootstrap error for `host`, if fresh."""
    if not host or is_local_host(host) or not is_valid_host(host):
        return ''
    now = time.time()
    with _BOOTSTRAP_ERR_LOCK:
        cached = _LAST_BOOTSTRAP_ERR.get(host)
        if cached is not None and (now - cached[0]) <= max_age and cached[1]:
            return cached[1]
    try:
        from . import paths
        _lock_path, fail_path = paths.ssh_connect_paths(host)
        with open(fail_path, encoding='utf-8') as f:
            lines = f.read().splitlines()
        if len(lines) >= 2:
            parts = lines[0].strip().split()
            if parts:
                ts = float(parts[0])
                msg = _extract_concise_ssh_error(lines[1])
                if msg and (now - ts) <= max_age:
                    with _BOOTSTRAP_ERR_LOCK:
                        _LAST_BOOTSTRAP_ERR[host] = (ts, msg)
                    return msg
    except (OSError, ValueError):
        pass
    return ''


def get_control_master_config_cached(
    host: str,
    *,
    ssh_bin: str | None = None,
) -> dict[str, object]:
    """Cached wrapper around `get_control_master_config` (caches only `ok=True` results)."""
    eff_ssh = ssh_bin or get_ssh_bin()
    key = (eff_ssh, host)
    with _CM_CFG_LOCK:
        cached = _CM_CFG_CACHE.get(key)
        if cached is not None:
            return dict(cached)
    cfg = get_control_master_config(host, ssh_bin=eff_ssh)
    if cfg.get('ok'):
        with _CM_CFG_LOCK:
            _CM_CFG_CACHE[key] = dict(cfg)
    return cfg


def ensure_control_master(
    host: str,
    *,
    ssh_bin: str | None = None,
    connect_timeout: int = 10,
    wait_timeout: float = 30.0,
    fail_cooldown: float = 2.5,
    default_persist: str = '10m',
    label: str = 'mux',
) -> tuple[bool, int]:
    """Serialize cold ControlMaster bootstrap across processes/threads via per-host flock.

    Shares `paths.ssh_connect_paths(host)` with `ssh.py` so concurrent startup workspace
    claims and pane attaches trigger at most ONE cold SSH handshake / security-key tap.
    Returns `(True, 0)` if ControlMaster is disabled, already alive, or just established.
    """
    if not host or is_local_host(host) or not is_valid_host(host):
        return (True, 0)
    eff_ssh = ssh_bin or get_ssh_bin()
    cm_cfg = get_control_master_config_cached(host, ssh_bin=eff_ssh)
    if not cm_cfg.get('enabled'):
        return (True, 0)
    if is_control_master_alive(host, ssh_bin=eff_ssh):
        return (True, 0)

    from . import paths
    paths.ensure_state_dir()
    lock_path, fail_path = paths.ssh_connect_paths(host)

    def _read_fail() -> tuple[float, int, str] | None:
        try:
            with open(fail_path, encoding='utf-8') as f:
                lines = f.read().splitlines()
            if not lines:
                return None
            parts = lines[0].strip().split()
            if not parts:
                return None
            msg = _extract_concise_ssh_error(lines[1]) if len(lines) >= 2 else ''
            return (float(parts[0]), int(parts[1]) if len(parts) >= 2 else 255, msg)
        except (OSError, ValueError):
            return None

    def _write_fail(ts: float, rc_v: int = 255, err_msg: str = '') -> None:
        clean_err = _extract_concise_ssh_error(err_msg)
        tmp = f'{fail_path}.{os.getpid()}.tmp'
        with suppress(OSError):
            with open(tmp, 'w', encoding='utf-8') as f:
                f.write(f'{ts:.3f} {int(rc_v)}\n')
                if clean_err:
                    f.write(f'{clean_err}\n')
            os.replace(tmp, fail_path)

    wait_started = time.time()
    recent = _read_fail()
    if recent is not None and (wait_started - recent[0]) < fail_cooldown:
        if recent[2]:
            _record_bootstrap_error(host, recent[2], ts=recent[0])
        return (False, recent[1] or 255)

    try:
        lf = open(lock_path, 'a+', encoding='utf-8')
    except OSError:
        return (True, 0)

    locked = False
    waited = False
    try:
        deadline = time.monotonic() + max(2.0, wait_timeout)
        last_check = time.monotonic()
        while True:
            try:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except BlockingIOError:
                pass
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EINTR):
                    return (True, 0)
            waited = True
            now_m = time.monotonic()
            if now_m - last_check >= 0.3:
                last_check = now_m
                if is_control_master_alive(host, ssh_bin=eff_ssh):
                    return (True, 0)
            if now_m >= deadline:
                return (False, 255)
            time.sleep(0.1)

        if is_control_master_alive(host, ssh_bin=eff_ssh):
            return (True, 0)

        recent2 = _read_fail()
        if recent2 is not None:
            age = time.time() - recent2[0]
            if (waited and recent2[0] >= wait_started - 0.5 and age < fail_cooldown) or age < fail_cooldown:
                if recent2[2]:
                    _record_bootstrap_error(host, recent2[2], ts=recent2[0])
                return (False, recent2[1] or 255)

        with suppress(OSError):
            lf.seek(0)
            lf.truncate()
            lf.write(f'{label}\n{os.getpid()}\n')
            lf.flush()
        with suppress(OSError):
            if os.path.exists(fail_path):
                os.unlink(fail_path)

        unlink_dead_cm_sockets()
        cpath = str(cm_cfg.get('control_path') or '').strip()
        if cpath:
            unlink_dead_unix_socket(cpath)

        extra_opts: list[str] = []
        if not cm_cfg.get('has_persist'):
            extra_opts.extend(['-o', f'ControlPersist={default_persist}'])
        boot_cmd = ssh_argv(
            host,
            'true',
            ssh_bin=eff_ssh,
            stdin_null=True,
            disable_tty=True,
            connect_timeout=connect_timeout if connect_timeout > 0 else None,
            options=extra_opts,
        )
        err_detail = ''
        err_tmp = None
        try:
            # Use a regular TemporaryFile (NOT subprocess.PIPE) so an inherited stderr FD
            # in OpenSSH's background ControlPersist master never blocks subprocess.run().
            err_tmp = tempfile.TemporaryFile(mode='w+b')
            res = subprocess.run(
                boot_cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=err_tmp,
                timeout=max(float(connect_timeout) + 15.0, 20.0),
                check=False,
            )
            rc = res.returncode
            with suppress(OSError):
                err_tmp.seek(0)
                raw_err = err_tmp.read(8192).decode('utf-8', errors='replace')
                err_detail = _extract_concise_ssh_error(raw_err)
        except subprocess.TimeoutExpired:
            rc = 255
            err_detail = f'SSH connection timed out ({host})'
        except Exception as exc:
            rc = 255
            err_detail = _extract_concise_ssh_error(str(exc))
        finally:
            if err_tmp is not None:
                with suppress(OSError):
                    err_tmp.close()
        if is_control_master_alive(host, ssh_bin=eff_ssh) or rc == 0:
            _record_bootstrap_error(host, '')
            return (True, 0)
        now_fail = time.time()
        _record_bootstrap_error(host, err_detail, ts=now_fail)
        _write_fail(now_fail, 255, err_detail)
        return (False, rc or 255)
    finally:
        if locked:
            with suppress(OSError):
                lf.seek(0)
                lf.truncate()
                lf.flush()
            with suppress(OSError):
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
        with suppress(OSError):
            lf.close()


DEFAULT_WOL_WAIT_SECS = 25.0


def _is_ipv4(val: str) -> bool:
    try:
        ipaddress.IPv4Address(val)
        return True
    except ValueError:
        return False


def _host_patterns_match(host: str, patterns: list[str]) -> bool:
    matched = False
    for pat in patterns:
        if pat.startswith('!'):
            if fnmatch.fnmatch(host, pat[1:]):
                return False
        elif fnmatch.fnmatch(host, pat):
            matched = True
    return matched


def load_wol_config(host: str, config_path: str | None = None) -> dict[str, object] | None:
    """Read optional `# wol-*` directives for `host` from `~/.ssh/config` (following `Include`)."""
    if not host or is_local_host(host) or not is_valid_host(host):
        return None
    cfg: dict[str, object] = {}
    visited: set[str] = set()
    ssh_dir = os.path.expanduser('~/.ssh')
    root = config_path or os.path.join(ssh_dir, 'config')

    def _parse(path: str) -> None:
        real = os.path.realpath(path)
        if real in visited or not os.path.isfile(real):
            return
        visited.add(real)
        try:
            with open(real, encoding='utf-8', errors='replace') as f:
                lines = f.readlines()
        except OSError:
            return

        in_match = False
        for raw in lines:
            s = raw.strip()
            if not s:
                continue
            if s.startswith('#'):
                if not in_match:
                    continue
                m = re.match(r'^#\s*wol-([a-z0-9_-]+)\s*[:=\s]\s*(.+?)\s*$', s, re.IGNORECASE)
                if m:
                    key = m.group(1).lower()
                    val = m.group(2).strip()
                    cfg.setdefault(key, val)
                continue

            parts = s.split(None, 1)
            if len(parts) < 2:
                continue
            kw = parts[0].lower()
            arg = parts[1].strip()
            if kw == 'include':
                for pat in arg.split():
                    expanded = os.path.expanduser(pat)
                    if not os.path.isabs(expanded):
                        expanded = os.path.join(ssh_dir, expanded)
                    for inc in sorted(glob.glob(expanded)):
                        _parse(inc)
            elif kw == 'host':
                in_match = _host_patterns_match(host, arg.split())
            elif kw == 'match':
                in_match = False
            elif in_match:
                if kw == 'hostname':
                    cfg.setdefault('hostname', arg)
                elif kw == 'port':
                    with suppress(ValueError):
                        cfg.setdefault('port', int(arg))

    _parse(root)
    mac = str(cfg.get('mac') or '').strip()
    if not mac:
        return None

    hostname = str(cfg.get('hostname') or '').strip()
    ip = str(cfg.get('ip') or '').strip()
    if not ip and _is_ipv4(hostname):
        ip = hostname
    mdns = str(cfg.get('mdns') or '').strip()
    if not mdns and hostname and not _is_ipv4(hostname):
        mdns = hostname
    broadcast = str(cfg.get('broadcast') or '').strip()
    if not broadcast and _is_ipv4(ip):
        broadcast = f"{ip.rsplit('.', 1)[0]}.255"
    if not broadcast:
        broadcast = '255.255.255.255'
    port = int(cfg.get('port') or 22)
    wait_secs = DEFAULT_WOL_WAIT_SECS
    if 'wait' in cfg:
        with suppress(ValueError):
            wait_secs = float(str(cfg['wait']))
    auto_wake = False
    if 'auto' in cfg:
        raw_auto = str(cfg['auto']).strip().lower()
        if raw_auto in ('0', 'no', 'false', 'off', 'manual', 'demand'):
            auto_wake = False
        elif raw_auto in ('1', 'yes', 'true', 'on', 'auto'):
            auto_wake = True

    return {
        'mac': mac,
        'broadcast': broadcast,
        'ip': ip,
        'mdns': mdns,
        'port': port,
        'wait_secs': wait_secs,
        'auto_wake': auto_wake,
    }


def is_wol_host(host: str, config_path: str | None = None) -> bool:
    """Return True if `host` has Wake-on-LAN (`# wol-mac`) configured in `~/.ssh/config`."""
    return load_wol_config(host, config_path=config_path) is not None


def is_same_lan(target_ip: str) -> bool:
    """Return True if our primary route to `target_ip` originates from the same /24 subnet."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((target_ip, 9))
            local_ip = s.getsockname()[0]
        return local_ip.rsplit('.', 1)[0] == target_ip.rsplit('.', 1)[0]
    except OSError:
        return False


def tcp_port_open(ip: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def send_wol_packet(mac: str, broadcast: str) -> bool:
    clean = mac.replace(':', '').replace('-', '').strip()
    if len(clean) != 12:
        return False
    try:
        payload = b'\xff' * 6 + bytes.fromhex(clean) * 16
    except ValueError:
        return False
    sent = False
    for addr in (broadcast, '255.255.255.255'):
        if not addr:
            continue
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                s.sendto(payload, (addr, 9))
            sent = True
        except OSError:
            continue
    return sent
