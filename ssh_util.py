"""Centralized SSH binary resolution, host validation, argv construction, and ControlMaster helpers.

All subprocess invocations of `ssh` in kitty-mux MUST go through `ssh_argv()` so
that:
  1. Hostnames are validated against `HOST_RE` (no leading `-`, no control chars,
     no whitespace, no option injection).
  2. `--` is always emitted immediately before the destination host.
"""

from __future__ import annotations

from contextlib import suppress
import errno
import glob
import os
import re
import shutil
import socket
import stat
import subprocess
from typing import Sequence

LOCAL_HOST_ALIAS = 'local'

# Strictly allow safe SSH host aliases / user@host / IPv6 literals without
# leading '-', whitespace, slashes, or control characters.
HOST_RE = re.compile(r'^[A-Za-z0-9_][A-Za-z0-9_.@:%+-]{0,254}$')


def is_local_host(host: str | None) -> bool:
    """Return True if `host` refers to the local machine alias."""
    return bool(host and host.strip().lower() == LOCAL_HOST_ALIAS)


def validate_host(host: str | None) -> str:
    """Validate and return a normalized SSH host string, or raise `ValueError`."""
    if not isinstance(host, str):
        raise ValueError('host must be a string')
    h = host.strip()
    if not h:
        raise ValueError('host must not be empty')
    if not HOST_RE.match(h):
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


def get_ssh_bin() -> str:
    """Resolve the `ssh` executable (env override -> config `[ssh].ssh_bin` -> PATH)."""
    env_bin = os.environ.get('KITTY_MUX_SSH_BIN', '').strip()
    if env_bin:
        return os.path.expanduser(env_bin)
    with suppress(Exception):
        from . import config as mux_config
        cfg_bin = str(((mux_config.load_config().get('ssh') or {}).get('ssh_bin') or '')).strip()
        if cfg_bin:
            return os.path.expanduser(cfg_bin)
    return shutil.which('ssh') or 'ssh'


SSH_BIN = get_ssh_bin()


def host_slug(host: str) -> str:
    """Return a filesystem-safe slug for a validated host string."""
    h = validate_host(host)
    return re.sub(r'[^A-Za-z0-9._-]+', '_', h) or 'host'


def ssh_argv(
    host: str,
    *remote_args: str,
    ssh_bin: str | None = None,
    options: Sequence[str] = (),
    batch_mode: bool = False,
    connect_timeout: int | None = None,
    control_master_no: bool = False,
    stdin_null: bool = False,
    disable_tty: bool = False,
    force_tty: bool = False,
) -> list[str]:
    """Build a safe `ssh` argv list with host validation and `--` separator."""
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
    if control_master_no:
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


def unlink_dead_cm_sockets(ssh_dir: str | None = None) -> list[str]:
    """Remove only confirmed-dead Unix domain sockets matching `~/.ssh/cm-*`.

    Verifies `S_ISSOCK` before probing and unlinks ONLY on `ECONNREFUSED` (never
    on timeout or unrelated errors so busy live ControlMasters are never dropped).
    """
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
        try:
            st = os.lstat(full)
        except OSError:
            continue
        if not stat.S_ISSOCK(st.st_mode):
            continue
        dead = False
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(0.3)
                s.connect(full)
        except OSError as err:
            if err.errno in (errno.ECONNREFUSED, errno.ENOENT):
                dead = True
        if dead:
            with suppress(OSError):
                os.unlink(full)
                removed.append(entry)
    return removed


def reset_ssh_control_masters(
    hosts: set[str] | None = None,
    *,
    include_all_config_hosts: bool = False,
    ssh_bin: str | None = None,
) -> list[str]:
    """Close SSH ControlMaster sockets for `hosts` (or all configured hosts when requested).

    When an explicit `hosts` set is given and `include_all_config_hosts` is False,
    ONLY those hosts are exited so healthy ControlMasters for other hosts remain
    untouched.
    """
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
