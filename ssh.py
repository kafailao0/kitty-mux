#!/usr/bin/env python3
"""Lightweight cross-platform auto-reconnect wrapper for Kitty `kitten ssh` + remote `shpool`.

Behavior:
  - Clean remote shell exit / intentional `shpool detach` (exit != 255): exits immediately
    so Kitty splits/tabs close normally (or `sp` returns to your local shell).
  - Unexpected SSH disconnect / unreachable / ControlMaster drop (exit 255): keeps the
    Kitty pane and split layout intact, resets terminal modes cleanly, prunes dead
    ControlMaster sockets safely, and automatically reconnects to the exact same
    `SHPOOL_SESSION` with backoff + interactive controls ([Enter] now, [r] reset SSH, [q] close).
"""

from __future__ import annotations

import argparse
import base64
from collections import deque
from contextlib import suppress
import errno
import fcntl
import fnmatch
import glob
import ipaddress
import json
import os
import random
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
from typing import Any, Callable

_PKG_PARENT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if _PKG_PARENT not in sys.path:
    sys.path.insert(0, _PKG_PARENT)

from kitty_mux import ctl_server
from kitty_mux import paths
from kitty_mux import reconnect_ui
from kitty_mux import ssh_util
from kitty_mux import var_schema
from kitty_mux import zmx

# Backoff schedule (seconds); resets to 1s whenever a session stays up >= STABLE_UPTIME_SECS
BACKOFF_SECS = (1, 2, 3, 5, 8, 10)
STABLE_UPTIME_SECS = 10.0
AUTO_RECONNECT_MAX_SECS = 180.0  # Give up auto-reconnecting after 3 minutes and wait for Enter
RESET_COOLDOWN_SECS = 5.0
BOOTSTRAP_FAIL_COOLDOWN_SECS = 2.5
BOOTSTRAP_LOCK_POLL_SECS = 0.1
BOOTSTRAP_CHECK_EVERY_SECS = 0.3
BOOTSTRAP_DEFAULT_PERSIST = '10m'
DEFAULT_WOL_WAIT_SECS = 25.0

_CM_CFG_CACHE: dict[tuple[str, str], dict[str, Any]] = {}

# Catppuccin Mocha ANSI accents (matching Kitty statusbar & popups)
RST = '\033[0m'
BOLD = '\033[1m'
DIM = '\033[2m'
FG_OVERLAY0 = '\033[38;2;108;112;134m'
FG_SUBTEXT0 = '\033[38;2;166;173;200m'
FG_TEXT = '\033[38;2;205;214;244m'
FG_YELLOW = '\033[38;2;249;226;175m'
FG_PEACH = '\033[38;2;250;179;135m'
FG_BLUE = '\033[38;2;137;180;250m'
FG_TEAL = '\033[38;2;148;226;213m'
FG_RED = '\033[38;2;243;139;168m'

# Safe cleanup if SSH drops mid-TUI (nvim, lazygit, etc.): disable mouse/paste/alt-screen/
# kitty-kbd, reset DECSTBM scroll region, show cursor, and reset SGR attributes.
_TTY_CLEANUP_SEQ = reconnect_ui.TTY_CLEANUP_SEQ

# Interactive stderr prompt substrings that should surface immediately to the user
# (e.g. hardware security-key touch or host-key prompt) while other SSH errors stay captured.
_INTERACTIVE_STDERR_TOKENS = (
    'confirm user presence',
    'enter pin',
    'touch',
    'passphrase',
    'password',
    'verification code',
    'continue connecting',
)

REMOTE_ZMX = (
    'sh -c \'export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"; '
    'for b in "$(command -v zmx 2>/dev/null)" "$HOME/.local/bin/zmx" "$HOME/.cargo/bin/zmx" /opt/homebrew/bin/zmx /usr/local/bin/zmx /usr/bin/zmx; do '
    '[ -x "$b" ] && exec "$b" "$@"; done; echo "zmx not found" >&2; exit 127\' _'
)


def _find_kitten() -> str:
    found = shutil.which('kitten')
    if found:
        return found
    for cand in (
        '/opt/homebrew/bin/kitten',
        '/usr/local/bin/kitten',
        '/Applications/kitty.app/Contents/MacOS/kitten',
        '/usr/bin/kitten',
    ):
        if os.path.exists(cand) and os.access(cand, os.X_OK):
            return cand
    return 'kitten'


def _find_ssh() -> str:
    return ssh_util.get_ssh_bin()


_is_local_host = ssh_util.is_local_host
_find_local_zmx = zmx.find_local_zmx


def _local_zmx_env() -> dict[str, str]:
    env = zmx.local_zmx_env()
    env['KMUX_MANAGED'] = '1'
    return env


def _parse_zmx_list_names(stdout: str) -> set[str]:
    return set(zmx.parse_zmx_list_detailed(stdout).keys())


def _resolve_local_auto_session(zmx_bin: str, prefix: str = 's') -> str:
    used: set[str] = set()
    try:
        res = subprocess.run(
            [zmx_bin, 'list', '--short'],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=2.0,
            env=_local_zmx_env(),
            check=False,
        )
        if res.returncode == 0:
            used = _parse_zmx_list_names(res.stdout)
    except Exception:
        pass
    n = 1
    while f'{prefix}{n}' in used:
        n += 1
    return f'{prefix}{n}'


def _emit_kitty_user_var(key: str, val: str) -> None:
    if not (sys.stdout.isatty() and os.environ.get('KITTY_WINDOW_ID')):
        return
    b64 = base64.b64encode(val.encode('utf-8')).decode('ascii') if val else ''
    with suppress(OSError):
        sys.stdout.write(f'\033]1337;SetUserVar={key}={b64}\033\\')
        sys.stdout.flush()


def _emit_ctl_signal(kind: str, payload: str = '') -> tuple[bool, str]:
    """Send an authenticated out-of-band helper signal over Kitty's local 0600 ctl socket (B1-3)."""
    return ctl_server.send_local_signal(kind, payload)


def _request_kitty_before_reconnect(
    host: str,
    *,
    reset: bool,
    auth_failed: bool,
    auto: bool,
    reason: str = '',
) -> bool:
    """Ask Kitty's local ctl socket if an external plugin handles pre-reconnect prep for `host`."""
    if not os.environ.get('KITTY_WINDOW_ID'):
        return False
    payload_str = json.dumps({
        'host': host,
        'reset': bool(reset),
        'auth_failed': bool(auth_failed),
        'auto': bool(auto),
        'reason': str(reason or '')[:240],
    }, separators=(',', ':'))
    ok, resp, _err = ctl_server.send_local_signal_ex('before_reconnect', payload_str, timeout=0.6)
    return bool(ok and isinstance(resp, dict) and resp.get('handled'))


def _notify_kitty_attach() -> None:
    """Signal Kitty to refresh this pane's attach-grace timestamp before replayed PTY output arrives (P1-7)."""
    if not os.environ.get('KITTY_WINDOW_ID'):
        return
    with suppress(Exception):
        ctl_server.send_local_signal('pane_attach', '', timeout=0.4)


def _tag_kitty_remote(host: str, session: str | None) -> None:
    """Notify Kitty's registry of an auto-resolved session name asynchronously without blocking connect (D-5)."""
    if not session or not os.environ.get('KITTY_WINDOW_ID'):
        return
    threading.Thread(
        target=ctl_server.send_local_signal,
        args=('pane_session', session),
        kwargs={'timeout': 1.5},
        name='kitty-mux-tag-session',
        daemon=True,
    ).start()


def _clear_kitty_remote() -> None:
    _emit_kitty_user_var('remote_cwd', '')
    with suppress(OSError):
        sys.stdout.write('\033]7501;state=clear\033\\')
        sys.stdout.flush()


def _unlink_dead_cm_sockets() -> list[str]:
    return ssh_util.unlink_dead_cm_sockets()


def _reset_control_master(ssh_bin: str, host: str, force: bool = False) -> bool:
    """Clean dead sockets; only issue `ssh -O exit` when forced or if master check hangs."""
    if not ssh_util.is_valid_host(host):
        return False
    _unlink_dead_cm_sockets()

    if not force:
        try:
            res = subprocess.run(
                ssh_util.ssh_argv(host, ssh_bin=ssh_bin, options=('-O', 'check')),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=1.5,
                check=False,
            )
            if res.returncode == 0:
                return False
            return False
        except subprocess.TimeoutExpired:
            pass
        except Exception:
            return False

    paths.ensure_state_dir()
    lock_path, stamp_path = paths.ssh_reset_paths(host)
    exit_argv = ssh_util.ssh_argv(host, ssh_bin=ssh_bin, options=('-O', 'exit'))
    try:
        with open(lock_path, 'a+', encoding='utf-8') as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            now = time.time()
            if not force and os.path.exists(stamp_path):
                with suppress(OSError, ValueError):
                    with open(stamp_path, encoding='utf-8') as sf:
                        last = float(sf.read().strip() or '0')
                    if now - last < RESET_COOLDOWN_SECS:
                        return False
            with suppress(Exception):
                subprocess.run(
                    exit_argv,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=2.0,
                    check=False,
                )
            _unlink_dead_cm_sockets()
            with suppress(OSError):
                with open(stamp_path, 'w', encoding='utf-8') as sf:
                    sf.write(f'{now:.3f}')
            return True
    except OSError:
        with suppress(Exception):
            subprocess.run(
                exit_argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
                check=False,
            )
        _unlink_dead_cm_sockets()
        return True


def _get_cached_cm_config(ssh_bin: str, host: str) -> dict[str, Any]:
    key = (ssh_bin, host)
    cached = _CM_CFG_CACHE.get(key)
    if cached is not None:
        return cached
    cfg = ssh_util.get_control_master_config(host, ssh_bin=ssh_bin)
    if cfg.get('ok'):
        _CM_CFG_CACHE[key] = cfg
    return cfg


def _read_bootstrap_fail_stamp(fail_path: str) -> tuple[float, int, str] | None:
    try:
        with open(fail_path, encoding='utf-8') as f:
            lines = f.read().splitlines()
        if not lines:
            return None
        parts = lines[0].strip().split()
        if not parts:
            return None
        ts = float(parts[0])
        rc = int(parts[1]) if len(parts) >= 2 else 255
        err_msg = ssh_util._extract_concise_ssh_error(lines[1]) if len(lines) >= 2 else ''
        return (ts, rc, err_msg)
    except (OSError, ValueError):
        return None


def _write_bootstrap_fail_stamp(fail_path: str, ts: float, rc: int = 255, err_msg: str = '') -> None:
    clean_err = ssh_util._extract_concise_ssh_error(err_msg) if err_msg else ''
    tmp = f'{fail_path}.{os.getpid()}.tmp'
    with suppress(OSError):
        with open(tmp, 'w', encoding='utf-8') as f:
            f.write(f'{ts:.3f} {int(rc)}\n')
            if clean_err:
                f.write(f'{clean_err}\n')
        os.replace(tmp, fail_path)


def _is_interactive_stderr_line(line: str) -> bool:
    low = (line or '').lower()
    return bool(low and any(tok in low for tok in _INTERACTIVE_STDERR_TOKENS))


def _run_bootstrap_wait_capture(
    cmd: list[str],
    active_proc: list[subprocess.Popen[Any] | None],
    *,
    on_live_line: Callable[[str], None] | None = None,
    on_tick: Callable[[], None] | None = None,
) -> tuple[int, str]:
    """Run short-lived ControlMaster bootstrap with stderr captured to a TemporaryFile.

    Uses a regular TemporaryFile (NOT subprocess.PIPE) so OpenSSH's background
    ControlPersist master never blocks process exit when it inherits fd 2.
    """
    prev_int = signal.signal(signal.SIGINT, lambda _s, _f: None)
    err_tmp = None
    last_pos = 0
    last_live = ''
    try:
        err_tmp = tempfile.TemporaryFile(mode='w+b')
        proc = subprocess.Popen(cmd, stderr=err_tmp)
        active_proc[0] = proc
        while True:
            rc = proc.poll()
            if on_live_line is not None and err_tmp is not None:
                with suppress(OSError):
                    err_tmp.seek(last_pos)
                    chunk = err_tmp.read(4096)
                    if chunk:
                        last_pos += len(chunk)
                        txt = chunk.decode('utf-8', errors='replace')
                        for raw_ln in txt.splitlines():
                            clean_ln = ssh_util._extract_concise_ssh_error(raw_ln)
                            if clean_ln and _is_interactive_stderr_line(clean_ln) and clean_ln != last_live:
                                last_live = clean_ln
                                on_live_line(clean_ln)
            if rc is not None:
                break
            if on_tick is not None:
                on_tick()
            time.sleep(0.1)
        err_detail = ''
        if err_tmp is not None:
            with suppress(OSError):
                err_tmp.seek(0)
                raw_err = err_tmp.read(16384).decode('utf-8', errors='replace')
                err_detail = ssh_util._extract_concise_ssh_error(raw_err)
        return (rc, err_detail)
    finally:
        active_proc[0] = None
        signal.signal(signal.SIGINT, prev_int)
        if err_tmp is not None:
            with suppress(OSError):
                err_tmp.close()


def _read_lock_leader_label(lock_path: str) -> str:
    try:
        with open(lock_path, encoding='utf-8') as f:
            line = f.readline().strip()
        return line[:48] if line else ''
    except OSError:
        return ''


def _ensure_control_master(
    ssh_bin: str,
    host: str,
    label: str,
    connect_timeout: int,
    active_proc: list[subprocess.Popen[Any] | None],
    terminated: list[bool],
    wake_flag: list[bool],
    *,
    ignore_fail_cooldown: bool = False,
    capture_stderr: bool = False,
    on_status: Callable[[str, str], None] | None = None,
    on_tick: Callable[[], None] | None = None,
    last_error: list[str] | None = None,
) -> tuple[bool, int]:
    """Serialize cold/reconnect SSH ControlMaster establishment per host.

    Fast path: if `ssh -O check` reports an already-live ControlMaster (or the host
    does not enable ControlMaster in SSH config), returns `(True, 0)` immediately so
    all panes attach in parallel with zero extra overhead.

    Cold path: acquires a per-host flock so only ONE pane runs the interactive SSH
    handshake (`ssh -n -T ... true`) to establish the shared ControlPersist master
    (requiring a single security-key tap instead of N simultaneous prompts). Waiting
    panes block politely until the master is ready, then attach in parallel. If the
    leader fails or is cancelled, a short shared failure stamp prevents N-1 cascading
    retry prompts while preserving normal backoff.
    """
    if not host or _is_local_host(host) or not ssh_util.is_valid_host(host):
        return (True, 0)

    cm_cfg = _get_cached_cm_config(ssh_bin, host)
    if not cm_cfg.get('enabled'):
        return (True, 0)

    # Fast path: ControlMaster is already live -> attach immediately in parallel.
    if ssh_util.is_control_master_alive(host, ssh_bin=ssh_bin):
        return (True, 0)

    paths.ensure_state_dir()
    lock_path, fail_path = paths.ssh_connect_paths(host)
    wait_started = time.time()

    if not ignore_fail_cooldown:
        recent = _read_bootstrap_fail_stamp(fail_path)
        if recent is not None and (wait_started - recent[0]) < BOOTSTRAP_FAIL_COOLDOWN_SECS:
            if last_error is not None and recent[2]:
                last_error[0] = recent[2]
            return (False, recent[1] or 255)

    try:
        lf = open(lock_path, 'a+', encoding='utf-8')
    except OSError:
        return (True, 0)

    locked = False
    waited = False
    try:
        last_check = time.monotonic()
        while not terminated[0]:
            try:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except BlockingIOError:
                pass
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EINTR):
                    return (True, 0)

            if not waited:
                waited = True
                leader = _read_lock_leader_label(lock_path)
                who = f' (authenticating in {leader})' if leader else ''
                if on_status is not None:
                    on_status('waiting', f'Waiting for shared SSH ControlMaster{who}…')
                elif sys.stdout.isatty():
                    sys.stdout.write(
                        f'{FG_TEAL}⏳{RST} {FG_SUBTEXT0}Waiting for shared SSH ControlMaster for '
                        f'{FG_TEXT}{host}{FG_SUBTEXT0}{who}…{RST}\n'
                    )
                    sys.stdout.flush()

            if on_tick is not None:
                on_tick()
            now_m = time.monotonic()
            if wake_flag[0] or (now_m - last_check >= BOOTSTRAP_CHECK_EVERY_SECS):
                last_check = now_m
                if ssh_util.is_control_master_alive(host, ssh_bin=ssh_bin):
                    return (True, 0)
            time.sleep(BOOTSTRAP_LOCK_POLL_SECS)

        if terminated[0]:
            return (False, 143)

        # Re-check under the lock in case the previous leader just brought the master up.
        if ssh_util.is_control_master_alive(host, ssh_bin=ssh_bin):
            return (True, 0)

        # If we waited behind a leader that just failed, back off together instead of cascading prompts.
        if waited or not ignore_fail_cooldown:
            recent = _read_bootstrap_fail_stamp(fail_path)
            if recent is not None:
                fail_ts, fail_rc, fail_err = recent
                age = time.time() - fail_ts
                if (waited and fail_ts >= wait_started - 0.5 and age < BOOTSTRAP_FAIL_COOLDOWN_SECS) or (
                    not ignore_fail_cooldown and age < BOOTSTRAP_FAIL_COOLDOWN_SECS
                ):
                    if last_error is not None and fail_err:
                        last_error[0] = fail_err
                    return (False, fail_rc or 255)

        # Single leader establishes the shared ControlMaster once.
        with suppress(OSError):
            lf.seek(0)
            lf.truncate()
            lf.write(f'{label}\n{os.getpid()}\n')
            lf.flush()
        with suppress(OSError):
            if os.path.exists(fail_path):
                os.unlink(fail_path)

        _unlink_dead_cm_sockets()
        cpath = str(cm_cfg.get('control_path') or '').strip()
        if cpath:
            ssh_util.unlink_dead_unix_socket(cpath)

        if on_status is not None:
            on_status('connecting', 'Establishing shared SSH ControlMaster…')
        elif sys.stdout.isatty():
            sys.stdout.write(
                f'{FG_BLUE}↻{RST} {FG_SUBTEXT0}Establishing shared SSH ControlMaster for '
                f'{FG_TEXT}{host}{FG_SUBTEXT0} ({label})…{RST}\n'
            )
            sys.stdout.flush()

        extra_opts: list[str] = []
        if not cm_cfg.get('has_persist'):
            extra_opts.extend(['-o', f'ControlPersist={BOOTSTRAP_DEFAULT_PERSIST}'])
        bootstrap_cmd = ssh_util.ssh_argv(
            host,
            'true',
            ssh_bin=ssh_bin,
            stdin_null=True,
            disable_tty=True,
            connect_timeout=connect_timeout if connect_timeout > 0 else None,
            options=extra_opts,
        )
        err_detail = ''
        if capture_stderr:
            def _on_live(live_msg: str) -> None:
                if on_status is not None:
                    on_status('prompt', live_msg)
                elif sys.stderr.isatty():
                    with suppress(OSError):
                        sys.stderr.write(f'{live_msg}\n')
                        sys.stderr.flush()

            rc, err_detail = _run_bootstrap_wait_capture(
                bootstrap_cmd,
                active_proc,
                on_live_line=_on_live,
                on_tick=on_tick,
            )
        else:
            rc = _run_child_wait(bootstrap_cmd, active_proc)
        if ssh_util.is_control_master_alive(host, ssh_bin=ssh_bin) or rc == 0:
            if last_error is not None:
                last_error[0] = ''
            ssh_util._record_bootstrap_error(host, '')
            return (True, 0)
        now_fail = time.time()
        if last_error is not None and err_detail:
            last_error[0] = err_detail
        ssh_util._record_bootstrap_error(host, err_detail, ts=now_fail)
        # Always write 255 for waiters so a Ctrl+C in the leader pane pauses waiters cleanly
        # instead of closing them or triggering N-1 cascading prompts.
        _write_bootstrap_fail_stamp(fail_path, now_fail, 255, err_detail)
        if rc < 0 or rc == 130:
            return (False, rc)
        return (False, 255)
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


def _ctl_dir_stamp_path(host: str) -> str:
    return os.path.join(paths.state_dir(), f'ctl-dir-{paths.safe_host_slug(host)}.ok')


def _is_valid_remote_ctl_dir(path: str) -> bool:
    """Validate an absolute remote directory path safe for OpenSSH ``-R <remote>:<local>``."""
    p = (path or '').strip()
    if not p or not p.startswith('/') or len(p) > 78:
        return False
    if ':' in p or any(ch.isspace() or ord(ch) < 32 for ch in p):
        return False
    if '..' in p.split('/'):
        return False
    return True


def _cached_remote_ctl_dir(host: str) -> str:
    """Return cached absolute remote ctl directory for ``host``, or ``''`` if uncached/legacy."""
    if not host or _is_local_host(host) or not ssh_util.is_valid_host(host):
        return ''
    stamp = _ctl_dir_stamp_path(host)
    try:
        with open(stamp, encoding='utf-8') as f:
            val = f.read().strip()
        return val if _is_valid_remote_ctl_dir(val) else ''
    except OSError:
        return ''


def _ensure_remote_ctl_dir(ssh_bin: str, host: str, *, mux_only: bool = False) -> str:
    """Ensure remote 0700 ctl/auto dirs exist and return the absolute remote ctl dir path (F-4b).

    OpenSSH ``sshd`` requires an absolute path for ``-R <remote_sock>:<local_sock>`` (its cwd is
    ``/``, not ``$HOME``). Cached per host via an atomic local stamp file so established hosts pay
    zero extra SSH round-trips.
    """
    if not host or _is_local_host(host) or not ssh_util.is_valid_host(host):
        return ''
    cached = _cached_remote_ctl_dir(host)
    if cached:
        return cached
    remote_probe = (
        'CTL_DIR="$HOME/.local/state/kitty-mux/ctl"; '
        'if [ "${#CTL_DIR}" -gt 72 ] && [ -n "${XDG_RUNTIME_DIR:-}" ] && [ -d "$XDG_RUNTIME_DIR" ]; then '
        'CTL_DIR="$XDG_RUNTIME_DIR/kitty-mux-ctl"; '
        'fi; '
        'mkdir -m 700 -p "$CTL_DIR" "$HOME/.local/state/kitty-mux/ctl" "$HOME/.local/state/kitty-mux/auto" '
        '&& chmod 700 "$CTL_DIR" "$HOME/.local/state/kitty-mux/ctl" "$HOME/.local/state/kitty-mux/auto" '
        '&& printf "%s\\n" "$CTL_DIR"'
    )
    try:
        argv = ssh_util.ssh_argv(
            host,
            f'sh -c {ssh_util.quote_remote_arg(remote_probe)}',
            ssh_bin=ssh_bin,
            stdin_null=True,
            disable_tty=True,
            batch_mode=True,
            mux_only=mux_only,
            connect_timeout=2,
        )
        res = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if res.returncode == 0:
            lines = [ln.strip() for ln in (res.stdout or '').splitlines() if ln.strip()]
            ctl_dir = lines[-1] if lines else ''
            if _is_valid_remote_ctl_dir(ctl_dir):
                paths.ensure_state_dir()
                stamp = _ctl_dir_stamp_path(host)
                tmp = f'{stamp}.{os.getpid()}.tmp'
                with suppress(OSError):
                    with open(tmp, 'w', encoding='utf-8') as f:
                        f.write(f'{ctl_dir}\n')
                    os.replace(tmp, stamp)
                return ctl_dir
    except Exception:
        pass
    return ''


def _resolve_local_ctl_sock(host: str) -> tuple[str, str]:
    """Return ``(local_ctl_sock, ktag)`` for forwarding to ``host``, or ``('', '')``."""
    try:
        clean_h = paths.safe_host_slug(host)
        state_dir = paths.state_dir()
        local_ctl_sock = ''
        kpid = (os.environ.get('KITTY_PID') or '').strip()
        if not kpid.isdigit():
            listen_on = os.environ.get('KITTY_LISTEN_ON', '')
            m_pid = re.search(r'kitty-(\d+)$', listen_on)
            kpid = m_pid.group(1) if m_pid else ''
        if kpid.isdigit():
            cand = paths.ctl_sock_path(host, int(kpid))
            if os.path.exists(cand):
                local_ctl_sock = cand
        if not local_ctl_sock:
            cands = sorted(glob.glob(os.path.join(state_dir, f'kmux-ctl-*-{clean_h}.sock')))
            if cands:
                local_ctl_sock = cands[-1]
        if local_ctl_sock and os.path.exists(local_ctl_sock):
            return (local_ctl_sock, kpid if kpid.isdigit() else str(os.getpid()))
    except Exception:
        pass
    return ('', '')


REPLAY_PRESERVE_KEYS: tuple[str, ...] = var_schema.STRUCTURAL_PANE_VARS


def _build_ssh_cmd(
    ssh_bin: str,
    host: str,
    session: str | None,
    auto: bool,
    remote_dir: str | None,
    connect_timeout: int,
    ws_id: str | None = None,
    exec_cmd: str | None = None,
    resurrect_cmd: str | None = None,
    prefill_cmd: str | None = None,
    auto_key: str | None = None,
    remote_ctl_dir: str | None = None,
    mux_only: bool = False,
    is_reconnect: bool = False,
) -> list[str]:
    extra_opts: list[str] = []

    # Forward host-scoped Kitty ctl Unix socket into a 0700 per-user dir on the remote host
    # using an ABSOLUTE remote path (OpenSSH sshd rejects relative -R Unix socket paths).
    ctl_remote_dir = (remote_ctl_dir or '').strip()
    if not _is_valid_remote_ctl_dir(ctl_remote_dir):
        ctl_remote_dir = _cached_remote_ctl_dir(host)
    ctl_remote_abs = ''
    local_ctl_sock, ktag = _resolve_local_ctl_sock(host)
    if local_ctl_sock and ctl_remote_dir:
        rand_tok = secrets.token_hex(6)
        ctl_remote_abs = f'{ctl_remote_dir.rstrip("/")}/kmux-ctl-{ktag}-{rand_tok}.sock'
        extra_opts.extend([
            '-o', 'ExitOnForwardFailure=no',
            '-o', 'StreamLocalBindUnlink=yes',
            '-R', f'{ctl_remote_abs}:{local_ctl_sock}',
        ])

    cmd = ssh_util.ssh_argv(
        host,
        ssh_bin=ssh_bin,
        force_tty=True,
        mux_only=mux_only,
        connect_timeout=connect_timeout if connect_timeout > 0 else None,
        options=extra_opts,
    )

    use_auto_alloc = bool(auto and not session)
    eff_sess = '' if use_auto_alloc else (session or 'main')
    eff_auto_key = (auto_key or f'{os.getpid()}_{secrets.token_hex(4)}') if use_auto_alloc else ''
    labels = f'managed_by=kmux ws_id={ws_id}' if ws_id else 'managed_by=kmux'
    env_parts = [
        f'KITTY_SSH_HOST={ssh_util.quote_remote_arg(host)}',
        'TERM=xterm-kitty',
        'COLORTERM=truecolor',
        'ZMX_NO_DETACH_KEY=1',
        'KMUX_MANAGED=1',
        f'KMUX_SESSION={ssh_util.quote_remote_arg(eff_sess)}',
        f'KMUX_LABELS={ssh_util.quote_remote_arg(labels)}',
    ]
    if use_auto_alloc:
        env_parts.append('KMUX_AUTO_ALLOC=1')
        env_parts.append(f'KMUX_AUTO_KEY={ssh_util.quote_remote_arg(eff_auto_key)}')
    if is_reconnect:
        env_parts.append('KMUX_IS_RECONNECT=1')
    if ws_id:
        env_parts.append(f'KMUX_WS_ID={ssh_util.quote_remote_arg(ws_id)}')
    if remote_dir:
        env_parts.append(f'KMUX_TARGET_DIR={ssh_util.quote_remote_arg(remote_dir)}')
    if exec_cmd:
        env_parts.append(f'KMUX_EXEC_CMD={ssh_util.quote_remote_arg(exec_cmd)}')
    elif resurrect_cmd:
        env_parts.append(f'KMUX_RESURRECT_CMD={ssh_util.quote_remote_arg(resurrect_cmd)}')
    elif prefill_cmd:
        env_parts.append(f'KMUX_PREFILL_CMD={ssh_util.quote_remote_arg(prefill_cmd)}')

    ctl_dir_expr = shlex.quote(ctl_remote_dir) if ctl_remote_dir else '"$HOME/.local/state/kitty-mux/ctl"'
    ctl_setup = (
        f'CTL_DIR={ctl_dir_expr}; '
        'HOME_CTL_DIR="$HOME/.local/state/kitty-mux/ctl"; '
        'RUN_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"; '
        'mkdir -m 700 -p "$CTL_DIR" "$HOME_CTL_DIR" 2>/dev/null || true; '
        'chmod 700 "$CTL_DIR" "$HOME_CTL_DIR" 2>/dev/null || true; '
    )
    ctl_cleanup_trap = ''
    if ctl_remote_abs:
        q_abs = shlex.quote(ctl_remote_abs)
        ctl_setup += (
            f'CTL_SOCK_ABS={q_abs}; '
            'if [ -S "$CTL_SOCK_ABS" ]; then '
            'chmod 600 "$CTL_SOCK_ABS" 2>/dev/null || true; '
            'ln -sfn "$CTL_SOCK_ABS" "$CTL_DIR/kmux-ctl.sock" 2>/dev/null || true; '
            '[ "$CTL_DIR" = "$HOME_CTL_DIR" ] || ln -sfn "$CTL_SOCK_ABS" "$HOME_CTL_DIR/kmux-ctl.sock" 2>/dev/null || true; '
            'if [ -n "$RUN_DIR" ] && [ -d "$RUN_DIR" ] && [ -w "$RUN_DIR" ]; then '
            'ln -sfn "$CTL_SOCK_ABS" "$RUN_DIR/kmux-ctl.sock" 2>/dev/null || true; '
            'export KMUX_CTL_SOCK="$RUN_DIR/kmux-ctl.sock"; '
            'else export KMUX_CTL_SOCK="$HOME_CTL_DIR/kmux-ctl.sock"; fi; '
            'fi; '
        )
        # F-4b: Fail-closed socket liveness probe before re-linking and pruning dead sockets.
        # Exit codes:
        #   0 = live (connect + optional ping succeeded)
        #   2 = provably dead (ECONNREFUSED/ENOENT — safe to unlink)
        #   3 = connect succeeded but ping timed out / closed empty (half-open sshd forward — never unlink)
        #   other = indeterminate error (SIGHUP, missing python3, etc. — never unlink)
        _sock_probe_py = (
            'import errno,socket,sys\n'
            's=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)\n'
            'do_ping=(len(sys.argv)>2 and sys.argv[2]=="1")\n'
            's.settimeout(0.4)\n'
            'try:\n'
            ' s.connect(sys.argv[1])\n'
            'except OSError as e:\n'
            ' s.close(); sys.exit(2 if e.errno in (errno.ECONNREFUSED, errno.ENOENT) else 1)\n'
            'if not do_ping:\n'
            ' s.close(); sys.exit(0)\n'
            'try:\n'
            ' s.sendall(b"{\\"op\\":\\"ping\\"}\\n")\n'
            ' buf=s.recv(512)\n'
            ' sys.exit(0 if b"\\"ok\\":true" in buf else 3)\n'
            'except OSError:\n'
            ' sys.exit(3)\n'
            'finally:\n'
            ' s.close()'
        )
        ctl_cleanup_trap = (
            f'_kmux_sock_live() {{ python3 -c \'{_sock_probe_py}\' "$1" "${{2:-0}}" 2>/dev/null; }}; '
            '_kmux_ctl_cleanup() { '
            'trap "" HUP INT TERM EXIT; '
            '_next=""; _fallback=""; _cands=""; '
            '_cands="$(ls -1t "$CTL_DIR"/kmux-ctl-*.sock 2>/dev/null || true)"; '
            'while IFS= read -r _c; do '
            '[ -n "$_c" ] && [ -S "$_c" ] || continue; '
            '[ "$_c" = "$CTL_SOCK_ABS" ] && continue; '
            'if [ -z "$_next" ]; then _kmux_sock_live "$_c" 1; _pr=$?; '
            'else _kmux_sock_live "$_c" 0; _pr=$?; fi; '
            'if [ "$_pr" -eq 0 ]; then [ -z "$_next" ] && _next="$_c"; '
            'elif [ "$_pr" -eq 2 ]; then rm -f "$_c" 2>/dev/null || true; '
            'elif [ -z "$_fallback" ]; then _fallback="$_c"; fi; '
            'done <<_KMUX_CTL_EOF\n$_cands\n_KMUX_CTL_EOF\n'
            '_pick="${_next:-$_fallback}"; '
            'for _lnk in "$CTL_DIR/kmux-ctl.sock" "$HOME_CTL_DIR/kmux-ctl.sock" "${RUN_DIR:-/nonexistent}/kmux-ctl.sock"; do '
            'if [ -L "$_lnk" ]; then '
            '_tgt="$(readlink "$_lnk" 2>/dev/null || true)"; '
            '_need_relink=0; '
            'if [ "$_tgt" = "$CTL_SOCK_ABS" ] || [ ! -S "$_lnk" ]; then _need_relink=1; '
            'elif [ -n "$_next" ] && [ "$_tgt" != "$_next" ] && ! _kmux_sock_live "$_lnk" 1; then _need_relink=1; fi; '
            'if [ "$_need_relink" -eq 1 ]; then '
            'if [ -n "$_pick" ]; then ln -sfn "$_pick" "$_lnk" 2>/dev/null || true; else rm -f "$_lnk" 2>/dev/null || true; fi; '
            'fi; fi; done; '
            'rm -f "$CTL_SOCK_ABS" 2>/dev/null || true; '
            '}; '
            'trap _kmux_ctl_cleanup EXIT HUP INT TERM; '
        )

    # P1-2 / F-4a: Atomic remote sN allocation under a per-user mkdir lock when --auto is used.
    # Prunes stale .lock dirs (>15s) and stale .sess files (not in zmx list & >15s), pins
    # KMUX_AUTO_KEY across reconnects, and removes $AUTO_MAP on clean zmx exit (_rc == 0).
    auto_alloc_snip = (
        'AUTO_MAP=""; '
        'if [ "${KMUX_AUTO_ALLOC:-0}" = "1" ] && [ -z "${KMUX_SESSION:-}" ]; then '
        'AUTO_DIR="$HOME/.local/state/kitty-mux/auto"; '
        'mkdir -m 700 -p "$AUTO_DIR" 2>/dev/null || true; '
        'AUTO_LOCK="$AUTO_DIR/.lock"; AUTO_MAP="$AUTO_DIR/${KMUX_AUTO_KEY:-$$}.sess"; '
        'if [ -f "$AUTO_MAP" ]; then KMUX_SESSION="$(cat "$AUTO_MAP" 2>/dev/null | tr -d "\\r\\n")"; fi; '
        'if [ -z "${KMUX_SESSION:-}" ]; then '
        'find "$AUTO_LOCK" -maxdepth 0 -mmin +1 -exec rmdir {} + 2>/dev/null || true; '
        '_i=0; while ! mkdir "$AUTO_LOCK" 2>/dev/null; do '
        '_i=$((_i + 1)); [ "$_i" -ge 50 ] && { rmdir "$AUTO_LOCK" 2>/dev/null || true; break; }; sleep 0.05; done; '
        '_live="$("$b" list --short 2>/dev/null)"; '
        '_used="$_live"; '
        'for _mf in "$AUTO_DIR"/*.sess; do [ -f "$_mf" ] || continue; '
        '_ms="$(cat "$_mf" 2>/dev/null | tr -d "\\r\\n")"; '
        'if [ -n "$_ms" ] && printf "%s\\n" "$_live" | grep -Fxq "$_ms"; then _used="$_used\n$_ms"; '
        'elif [ -n "$(find "$_mf" -mmin +1 2>/dev/null)" ]; then rm -f "$_mf" 2>/dev/null || true; '
        'else _used="$_used\n$_ms"; fi; done; '
        '_n=1; while [ "$_n" -le 999 ]; do '
        'if ! printf "%b\\n" "$_used" | grep -Fxq "s$_n"; then KMUX_SESSION="s$_n"; break; fi; '
        '_n=$((_n + 1)); done; '
        '[ -z "${KMUX_SESSION:-}" ] && KMUX_SESSION="s_$$_$(date +%s)"; '
        'printf "%s\\n" "$KMUX_SESSION" > "$AUTO_MAP" 2>/dev/null || true; '
        'rmdir "$AUTO_LOCK" 2>/dev/null || true; '
        'fi; export KMUX_SESSION; '
        'fi; '
    )

    # E-2: ALWAYS execute KMUX_RESURRECT_CMD via POSIX /bin/sh (never fish eval, where \'
    # escapes closing quotes inside single quotes), then exec user's login shell.
    need_post_hook = bool(ctl_cleanup_trap or use_auto_alloc)
    if need_post_hook:
        attach_prefix = ''
        attach_suffix = '; _rc=$?; [ "$_rc" -eq 0 ] && [ -n "${AUTO_MAP:-}" ] && rm -f "$AUTO_MAP" 2>/dev/null || true; exit "$_rc"'
    else:
        attach_prefix = 'exec '
        attach_suffix = ''

    # Replay durable server-side pane vars (pin_badge, tab_badge, notify_priority, etc.) ONLY
    # when reattaching to an already-live zmx session. Fail closed on `zmx list --short` errors
    # (never delete pane-vars unless zmx list exits 0 and excludes the session), emit explicit
    # empty clears for absent dynamic alert/badge keys so removed badges don't stick, preserve
    # manifest-backed identity vars (`pin_icon`, `tab_name`) across both attach & SSH reconnect
    # when absent from pane-vars, and terminate OSC 1337 with ST (P1-6).
    _pv_py = var_schema.build_remote_replay_py(preserve_vars=REPLAY_PRESERVE_KEYS)
    pane_vars_replay_snip = (
        '_PV_FILE="$HOME/.local/state/kitty-mux/pane-vars/$KMUX_SESSION.json"; '
        'if [ -n "${KMUX_SESSION:-}" ]; then '
        'if _PV_LIST="$("$b" list --short 2>/dev/null)"; then '
        'if printf "%s\\n" "$_PV_LIST" | grep -Fxq "$KMUX_SESSION"; then '
        f'python3 -c \'{_pv_py}\' "$_PV_FILE" "${{KMUX_IS_RECONNECT:-0}}" 2>/dev/null || true; '
        'elif [ -f "$_PV_FILE" ]; then rm -f "$_PV_FILE" 2>/dev/null || true; fi; '
        'fi; '
        'fi; '
    )

    exec_wrapper_q = shlex.quote(zmx.build_posix_wrapper_cmd(for_resurrect=False))
    resurrect_wrapper_q = shlex.quote(zmx.build_posix_wrapper_cmd(for_resurrect=True))
    remote_script = (
        'export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"; '
        f'{ctl_setup}'
        f'{ctl_cleanup_trap}'
        '[ -n "${KMUX_TARGET_DIR:-}" ] && cd "$KMUX_TARGET_DIR" 2>/dev/null || true; '
        'for b in "$(command -v zmx 2>/dev/null)" "$HOME/.local/bin/zmx" "$HOME/.cargo/bin/zmx" /opt/homebrew/bin/zmx /usr/local/bin/zmx /usr/bin/zmx; do '
        'if [ -x "$b" ]; then '
        f'{auto_alloc_snip}'
        f'{pane_vars_replay_snip}'
        'if [ -n "${KMUX_EXEC_CMD:-}" ] && ! "$b" list --short 2>/dev/null | grep -Fxq "$KMUX_SESSION"; then '
        f'{attach_prefix}"$b" attach --labels "$KMUX_LABELS" "$KMUX_SESSION" /bin/sh -c {exec_wrapper_q} _ "$KMUX_EXEC_CMD"{attach_suffix}; '
        'fi; '
        'if [ -n "${KMUX_RESURRECT_CMD:-}" ] && ! "$b" list --short 2>/dev/null | grep -Fxq "$KMUX_SESSION"; then '
        f'{attach_prefix}"$b" attach --labels "$KMUX_LABELS" "$KMUX_SESSION" /bin/sh -c {resurrect_wrapper_q} _ "$KMUX_RESURRECT_CMD"{attach_suffix}; '
        'fi; '
        'if [ -n "${KMUX_PREFILL_CMD:-}" ] && ! "$b" list --short 2>/dev/null | grep -Fxq "$KMUX_SESSION"; then '
        '(for _i in 1 2 3 4 5 6 7 8 9 10; do "$b" list --short 2>/dev/null | grep -Fxq "$KMUX_SESSION" && break; sleep 0.15; done; sleep 0.5; printf "%s" "$KMUX_PREFILL_CMD" | "$b" send "$KMUX_SESSION") >/dev/null 2>&1 & '
        'fi; '
        f'{attach_prefix}"$b" attach --labels "$KMUX_LABELS" "$KMUX_SESSION"{attach_suffix}; '
        'fi; '
        'done; echo "zmx not found" >&2; exit 127'
    )
    cmd.append('env ' + ' '.join(env_parts) + ' sh -c ' + ssh_util.quote_remote_arg(remote_script))
    return cmd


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


def _load_wol_config(host: str, config_path: str | None = None) -> dict[str, Any] | None:
    """Read optional `# wol-*` directives for `host` from ~/.ssh/config (following Include)."""
    cfg: dict[str, Any] = {}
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
            wait_secs = float(cfg['wait'])
    auto_wake = True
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
    """Return True if `host` has Wake-on-LAN (`# wol-mac`) configured in ~/.ssh/config."""
    if not host or _is_local_host(host) or not ssh_util.is_valid_host(host):
        return False
    return _load_wol_config(host, config_path=config_path) is not None


def is_wol_host_awake(
    host: str,
    ssh_bin: str | None = None,
    wol_cfg: dict[str, Any] | None = None,
) -> bool:
    """Passively check whether a WoL-configured host is already awake (NEVER sends WoL).

    Returns True for non-WoL hosts or when the host already has an active tunnel/ControlMaster
    or responds on its SSH TCP port within a short LAN probe timeout.
    """
    if not host or _is_local_host(host):
        return True
    cfg = wol_cfg if wol_cfg is not None else _load_wol_config(host)
    if not cfg:
        return True
    eff_ssh = ssh_bin or _find_ssh()
    if ssh_util.is_host_connected(host, timeout=0.8, ssh_bin=eff_ssh):
        return True
    probe_target = str(cfg.get('ip') or cfg.get('mdns') or '').strip()
    port = int(cfg.get('port') or 22)
    if not probe_target:
        return False
    return _tcp_port_open(probe_target, port, timeout=0.4)


def _is_same_lan(target_ip: str) -> bool:
    """Return True if our primary route to target_ip originates from the same /24 subnet."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((target_ip, 9))
            local_ip = s.getsockname()[0]
        return local_ip.rsplit('.', 1)[0] == target_ip.rsplit('.', 1)[0]
    except OSError:
        return False


def _tcp_port_open(ip: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def _send_wol_packet(mac: str, broadcast: str) -> bool:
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


def _maybe_wake_host(
    host: str,
    ssh_bin: str,
    wol_cfg: dict[str, Any] | None = None,
    force: bool = False,
    quiet: bool = False,
    on_status: Callable[[str, str], None] | None = None,
) -> bool:
    """Wake a suspended LAN host via WoL on explicit user connect; returns True if WoL was sent."""
    cfg = wol_cfg if wol_cfg is not None else _load_wol_config(host)
    if not cfg:
        return False
    ip = str(cfg.get('ip') or '')
    mac = str(cfg.get('mac') or '')
    broadcast = str(cfg.get('broadcast') or '255.255.255.255')
    mdns = str(cfg.get('mdns') or '')
    port = int(cfg.get('port') or 22)
    wait_secs = float(cfg.get('wait_secs') or DEFAULT_WOL_WAIT_SECS)
    probe_target = ip or mdns
    if not mac or not probe_target:
        return False

    if not force:
        # Fast path 1: existing ControlMaster is already alive (zero network I/O)
        if ssh_util.is_control_master_alive(host, timeout=0.8, ssh_bin=ssh_bin):
            return False
        # Fast path 2: TCP port 22 is already reachable (~5ms on LAN)
        if _tcp_port_open(probe_target, port, timeout=0.4):
            return False
        # Skip WoL if we're not on the same local subnet (e.g., away from home WiFi)
        if ip and not _is_same_lan(ip):
            return False

    if not _send_wol_packet(mac, broadcast):
        return False

    started = time.monotonic()
    deadline = started + wait_secs
    resent = False
    is_tty = (not quiet) and (on_status is None) and sys.stdout.isatty()
    last_shown = -1

    while time.monotonic() < deadline:
        elapsed = time.monotonic() - started
        if not resent and elapsed >= 5.0:
            _send_wol_packet(mac, broadcast)
            resent = True

        secs = int(elapsed)
        if secs != last_shown:
            last_shown = secs
            if on_status is not None:
                on_status('waking', f'Waking {host} via Wake-on-LAN ({secs}s)…')
            elif is_tty:
                sys.stdout.write(
                    f'\r\033[K{FG_YELLOW}⚡{RST} {FG_TEXT}Waking {BOLD}{host}{RST}'
                    f'{FG_SUBTEXT0} via Wake-on-LAN ({secs}s)…{RST}'
                )
                sys.stdout.flush()

        if _tcp_port_open(probe_target, port, timeout=0.5):
            # Give Avahi/mDNS a brief moment if needed so HostName <host>.local resolves
            if mdns and mdns != probe_target:
                mdns_deadline = time.monotonic() + 2.5
                while time.monotonic() < mdns_deadline:
                    try:
                        socket.getaddrinfo(mdns, port)
                        break
                    except OSError:
                        time.sleep(0.2)
            _unlink_dead_cm_sockets()
            total = time.monotonic() - started
            if on_status is not None:
                on_status('ok', f'{host} is awake ({total:.1f}s)')
            elif is_tty:
                sys.stdout.write(
                    f'\r\033[K{FG_TEAL}✓{RST} {FG_TEXT}{host}{FG_SUBTEXT0} is awake ({total:.1f}s){RST}\n'
                )
                sys.stdout.flush()
            return True
        time.sleep(0.3)

    if on_status is not None:
        on_status('disconnected', f'{host} did not respond within {int(wait_secs)}s')
    elif is_tty:
        sys.stdout.write(
            f'\r\033[K{FG_YELLOW}⚠{RST} {FG_SUBTEXT0}{host} did not respond within {int(wait_secs)}s{RST}\n'
        )
        sys.stdout.flush()
    return True


def _build_retry_actions(*, paused: bool, can_wake: bool) -> list[tuple[str, str]]:
    actions: list[tuple[str, str]] = [('Enter', 'reconnect' if paused else 'now')]
    if os.environ.get('KITTY_WINDOW_ID'):
        actions.append(('a', 'all panes'))
    if can_wake:
        actions.append(('w', 'wake'))
    actions.append(('r', 'reset SSH'))
    actions.append(('q', 'close'))
    return actions


def _wait_for_retry(
    delay: float | None,
    host: str,
    label: str,
    attempt: int,
    can_wake: bool = False,
    wake_flag: list[bool] | None = None,
    *,
    ui: reconnect_ui.AltScreenUI | None = None,
    error_detail: str = '',
    meta: str = '',
) -> str:
    """Interactive countdown (or indefinite wait when delay is None).

    Returns 'retry' | 'now' | 'all' | 'wake' | 'reset' | 'quit'.
    """
    if not sys.stdin.isatty():
        if delay is None:
            return 'quit'
        time.sleep(delay)
        return 'retry'

    use_ui = ui is not None and ui.enabled
    fd = sys.stdin.fileno()
    orig = None
    with suppress(termios.error, OSError):
        orig = termios.tcgetattr(fd)
        tty.setcbreak(fd)
        attrs = termios.tcgetattr(fd)
        attrs[3] &= ~termios.ECHO
        termios.tcsetattr(fd, termios.TCSANOW, attrs)

    winch_r, winch_w = -1, -1
    prev_winch = None
    if use_ui:
        with suppress(OSError):
            winch_r, winch_w = os.pipe()
            for pfd in (winch_r, winch_w):
                fl = fcntl.fcntl(pfd, fcntl.F_GETFL)
                fcntl.fcntl(pfd, fcntl.F_SETFL, fl | os.O_NONBLOCK)

            def _on_winch(_sig: int, _frame: Any) -> None:
                with suppress(OSError):
                    os.write(winch_w, b'W')

            prev_winch = signal.signal(signal.SIGWINCH, _on_winch)

    deadline = (time.monotonic() + delay) if delay is not None else None
    last_shown = -1
    cur_detail = error_detail
    wake_hint = f'[{FG_TEXT}w{FG_OVERLAY0}] wake  ' if can_wake else ''
    all_hint = f'[{FG_TEXT}a{FG_OVERLAY0}] all panes  ' if os.environ.get('KITTY_WINDOW_ID') else ''
    wait_marker = paths.ssh_wait_marker_path()
    pause_marker = paths.ssh_pause_marker_path()
    auto_hook_tried = False
    with suppress(OSError):
        paths.ensure_state_dir()
        if os.path.exists(pause_marker):
            os.unlink(pause_marker)
        with open(wait_marker, 'w', encoding='utf-8') as mf:
            mf.write(host)
    try:
        if deadline is None:
            if use_ui and ui is not None:
                ui.render(
                    host,
                    label,
                    'paused',
                    headline='Auto-reconnect paused',
                    detail=cur_detail,
                    meta=meta,
                    actions=_build_retry_actions(paused=True, can_wake=can_wake),
                )
            else:
                sys.stdout.write(
                    f'\r\033[K{FG_YELLOW}⏸{RST} {FG_TEXT}Auto-reconnect paused for {BOLD}{host}{RST}'
                    f'{FG_SUBTEXT0} ({label})'
                    f'  {FG_OVERLAY0}[{FG_TEXT}Enter{FG_OVERLAY0}] reconnect  '
                    f'{all_hint}'
                    f'{wake_hint}'
                    f'[{FG_TEXT}r{FG_OVERLAY0}] reset SSH  '
                    f'[{FG_TEXT}q{FG_OVERLAY0}] close{RST}'
                )
                sys.stdout.flush()

        def _render_preparing(headline_txt: str) -> None:
            if use_ui and ui is not None:
                ui.render(
                    host,
                    label,
                    'connecting',
                    headline=headline_txt,
                    detail=cur_detail,
                    meta=meta,
                    actions=_build_retry_actions(paused=True, can_wake=can_wake),
                )
            else:
                sys.stdout.write(
                    f'\r\033[K{FG_TEAL}↻{RST} {FG_SUBTEXT0}{headline_txt}{RST}'
                )
                sys.stdout.flush()

        while True:
            if wake_flag and wake_flag[0]:
                wake_flag[0] = False
                if not use_ui:
                    sys.stdout.write('\r\033[K')
                    sys.stdout.flush()
                return 'now'

            if os.path.exists(pause_marker):
                p_auth = False
                p_det = ''
                with suppress(OSError):
                    with open(pause_marker, encoding='utf-8') as pf:
                        plines = pf.read().splitlines()
                    if plines:
                        p_auth = plines[0].strip() == '1'
                    if len(plines) >= 2 and plines[1].strip():
                        p_det = plines[1].strip()
                    os.unlink(pause_marker)
                if p_det:
                    cur_detail = p_det
                deadline = None
                p_hl = 'Auth required — auto-reconnect paused' if p_auth else 'Auto-reconnect paused'
                if use_ui and ui is not None:
                    ui.render(
                        host,
                        label,
                        'paused',
                        headline=p_hl,
                        detail=cur_detail,
                        meta=meta,
                        actions=_build_retry_actions(paused=True, can_wake=can_wake),
                    )
                else:
                    sys.stdout.write(
                        f'\r\033[K{FG_YELLOW}⏸{RST} {FG_TEXT}{p_hl} for {BOLD}{host}{RST}'
                        f'{FG_SUBTEXT0} ({label})'
                        f'  {FG_OVERLAY0}[{FG_TEXT}Enter{FG_OVERLAY0}] reconnect  '
                        f'{all_hint}'
                        f'{wake_hint}'
                        f'[{FG_TEXT}r{FG_OVERLAY0}] reset SSH  '
                        f'[{FG_TEXT}q{FG_OVERLAY0}] close{RST}'
                    )
                    sys.stdout.flush()

            timeout: float | None = 0.15
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    if not auto_hook_tried and _request_kitty_before_reconnect(
                        host,
                        reset=False,
                        auth_failed=ssh_util.is_auth_failure(cur_detail),
                        auto=True,
                        reason=cur_detail,
                    ):
                        auto_hook_tried = True
                        deadline = None
                        _render_preparing(f'Preparing connection to {host}…')
                        continue
                    if not use_ui:
                        sys.stdout.write('\r\033[K')
                        sys.stdout.flush()
                    return 'retry'

                secs = max(1, int(rem + 0.999))
                if secs != last_shown:
                    last_shown = secs
                    attempt_str = f' (attempt #{attempt})' if attempt > 1 else ''
                    if use_ui and ui is not None:
                        ui.render(
                            host,
                            label,
                            'reconnecting',
                            headline=f'Reconnecting in {secs}s…{attempt_str}',
                            detail=cur_detail,
                            meta=meta,
                            actions=_build_retry_actions(paused=False, can_wake=can_wake),
                        )
                    else:
                        sys.stdout.write(
                            f'\r\033[K{FG_YELLOW}↻{RST} {FG_TEXT}Reconnecting to {BOLD}{host}{RST}'
                            f'{FG_SUBTEXT0} ({label}) in {FG_PEACH}{secs}s{FG_SUBTEXT0}…{attempt_str}'
                            f'  {FG_OVERLAY0}[{FG_TEXT}Enter{FG_OVERLAY0}] now  '
                            f'{all_hint}'
                            f'{wake_hint}'
                            f'[{FG_TEXT}r{FG_OVERLAY0}] reset SSH  '
                            f'[{FG_TEXT}q{FG_OVERLAY0}] close{RST}'
                        )
                        sys.stdout.flush()
                timeout = min(0.15, max(0.02, rem))

            rlist = [fd, winch_r] if winch_r >= 0 else [fd]
            try:
                r, _, _ = select.select(rlist, [], [], timeout)
            except InterruptedError:
                continue
            if winch_r >= 0 and winch_r in r:
                with suppress(OSError):
                    while os.read(winch_r, 256):
                        pass
                if use_ui and ui is not None:
                    ui.redraw()
            if fd not in r:
                continue

            raw = os.read(fd, 32)
            if not raw:
                return 'quit'
            if raw in (b'\r', b'\n', b' '):
                if _request_kitty_before_reconnect(
                    host,
                    reset=False,
                    auth_failed=ssh_util.is_auth_failure(cur_detail),
                    auto=False,
                    reason=cur_detail,
                ):
                    deadline = None
                    _render_preparing(f'Preparing connection to {host}…')
                    continue
                if not use_ui:
                    sys.stdout.write('\r\033[K')
                    sys.stdout.flush()
                return 'now'
            if raw in (b'a', b'A') and os.environ.get('KITTY_WINDOW_ID'):
                _render_preparing(f'Reconnecting all panes for {host}…')
                triggered = False
                ok_sig, sig_err = _emit_ctl_signal('reconnect_host', host)
                if ok_sig:
                    triggered = True
                else:
                    listen_on = os.environ.get('KITTY_LISTEN_ON', '').strip()
                    if listen_on:
                        with suppress(Exception):
                            res_rc = subprocess.run(
                                [
                                    _find_kitten(), '@', '--to', listen_on,
                                    'action', 'kitten', 'kitty_mux/kitten.py', 'reconnect_host', host,
                                ],
                                stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                timeout=2.0,
                                check=False,
                            )
                            triggered = (res_rc.returncode == 0)
                if triggered:
                    # Stay in wait loop so SIGUSR2 wakes this pane (and user can still press Enter/q)
                    deadline = None
                else:
                    # Never park forever if Kitty could not be reached (B1-3)
                    err_txt = f'Host reconnect failed ({sig_err or "Kitty unreachable"}); retrying locally…'
                    if use_ui and ui is not None:
                        cur_detail = err_txt
                        ui.render(
                            host,
                            label,
                            'error',
                            headline='Retrying locally…',
                            detail=cur_detail,
                            meta=meta,
                            actions=_build_retry_actions(paused=False, can_wake=can_wake),
                        )
                    else:
                        sys.stdout.write(
                            f'\r\033[K{FG_RED}✖{RST} {FG_SUBTEXT0}{err_txt}{RST}\n'
                        )
                        sys.stdout.flush()
                    return 'reset'
                continue
            if can_wake and raw in (b'w', b'W'):
                if not use_ui:
                    sys.stdout.write('\r\033[K')
                    sys.stdout.flush()
                return 'wake'
            if raw in (b'r', b'R'):
                if _request_kitty_before_reconnect(
                    host,
                    reset=True,
                    auth_failed=ssh_util.is_auth_failure(cur_detail),
                    auto=False,
                    reason=cur_detail,
                ):
                    deadline = None
                    _render_preparing(f'Preparing connection & resetting SSH for {host}…')
                    continue
                if not use_ui:
                    sys.stdout.write('\r\033[K')
                    sys.stdout.flush()
                return 'reset'
            if raw in (b'q', b'Q', b'\x03', b'\x04'):
                if not use_ui:
                    sys.stdout.write('\r\033[K')
                    sys.stdout.flush()
                return 'quit'
    finally:
        if prev_winch is not None:
            with suppress(Exception):
                signal.signal(signal.SIGWINCH, prev_winch)
        for pfd in (winch_r, winch_w):
            if pfd >= 0:
                with suppress(OSError):
                    os.close(pfd)
        for mp in (wait_marker, pause_marker):
            with suppress(OSError):
                if os.path.exists(mp):
                    os.unlink(mp)
        if orig is not None:
            with suppress(termios.error, OSError):
                termios.tcsetattr(fd, termios.TCSANOW, orig)


def _replay_local_pane_vars(
    session: str,
    already_live: bool | None,
    *,
    clear_missing: bool = False,
    preserve_keys: tuple[str, ...] = (),
) -> None:
    """Replay durable local pane-vars on live zmx reattach, or prune stale file when confirmed dead (P1-6).

    Fail-closed: when `already_live is None` (e.g. `zmx list --short` errored), never delete the file.
    """
    if not session or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.@:-]{0,127}', session):
        return
    if already_live is None:
        return
    pdir = os.path.expanduser(
        (os.environ.get('KITTY_MUX_PANE_VARS_DIR') or '').strip()
        or '~/.local/state/kitty-mux/pane-vars'
    )
    pv_path = os.path.join(pdir, f'{session}.json')
    if already_live is False:
        if os.path.isfile(pv_path):
            with suppress(OSError):
                os.unlink(pv_path)
        return
    allowed = var_schema.PERSISTED_PANE_VARS
    data: dict[str, Any] = {}
    if os.path.isfile(pv_path):
        try:
            with open(pv_path, encoding='utf-8') as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                data = raw
        except Exception:
            data = {}
    elif not clear_missing:
        return
    for k in allowed:
        v = data.get(k)
        if isinstance(v, str) and v:
            _emit_kitty_user_var(k, v)
        elif clear_missing and k not in preserve_keys:
            _emit_kitty_user_var(k, '')


def _run_local_loop(
    session: str | None = 'main',
    auto: bool = False,
    remote_dir: str | None = None,
    ws_id: str | None = None,
    client_id: str | None = None,
    exec_cmd: str | None = None,
    resurrect_cmd: str | None = None,
    prefill_cmd: str | None = None,
) -> int:
    zmx_bin = _find_local_zmx()
    if not zmx_bin:
        sys.stderr.write(f'{FG_RED}zmx not found on local machine{RST}\n')
        return 127

    if auto and not session:
        session = _resolve_local_auto_session(zmx_bin)
    eff_session = session or 'main'

    tty_fd = sys.stdin.fileno() if sys.stdin.isatty() else -1
    saved_termios: list[Any] | None = None
    if tty_fd >= 0:
        with suppress(termios.error, OSError):
            saved_termios = termios.tcgetattr(tty_fd)

    active_proc: list[subprocess.Popen[Any] | None] = [None]
    terminated = [False]

    def _on_term(sig: int, _frame: Any) -> None:
        terminated[0] = True
        p = active_proc[0]
        if p is not None and p.poll() is None:
            with suppress(OSError):
                p.terminate()
        raise SystemExit(128 + sig)

    def _ignore_sigint_in_parent(_sig: int, _frame: Any) -> None:
        pass

    signal.signal(signal.SIGTERM, _on_term)
    with suppress(Exception):
        signal.signal(signal.SIGHUP, _on_term)

    # Only signal Kitty when ssh.py resolved --auto itself (explicit --session= is already in child.argv, D-5)
    if auto:
        _tag_kitty_remote('local', eff_session)
    labels = f'managed_by=kmux ws_id={ws_id}' if ws_id else 'managed_by=kmux'
    cmd = [zmx_bin, 'attach', '--labels', labels, eff_session]
    pending_local_prefill = ''
    already_live: bool | None = None
    try:
        lr = subprocess.run(
            [zmx_bin, 'list', '--short'],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=2.0,
            env=_local_zmx_env(),
            check=False,
        )
        if lr.returncode == 0:
            already_live = eff_session in _parse_zmx_list_names(lr.stdout)
    except Exception:
        already_live = None
    _notify_kitty_attach()
    _replay_local_pane_vars(eff_session, already_live, clear_missing=True, preserve_keys=REPLAY_PRESERVE_KEYS)
    if exec_cmd or resurrect_cmd or prefill_cmd:
        if not already_live:
            if exec_cmd:
                cmd.extend(['/bin/sh', '-c', zmx.build_posix_wrapper_cmd(for_resurrect=False), '_', exec_cmd])
            elif resurrect_cmd:
                # E-2: Always execute POSIX shlex-quoted resurrect_cmd under POSIX /bin/sh
                # (never fish eval, where \' escapes closing single quotes), then exec login shell.
                cmd.extend(['/bin/sh', '-c', zmx.build_posix_wrapper_cmd(for_resurrect=True), '_', resurrect_cmd])
            elif prefill_cmd:
                pending_local_prefill = prefill_cmd

    if pending_local_prefill:
        _send_local_prefill_async(zmx_bin, eff_session, pending_local_prefill)

    eff_cwd = (
        remote_dir
        if (remote_dir and os.path.isdir(remote_dir) and os.access(remote_dir, os.X_OK))
        else None
    )
    try:
        rc = _run_child_wait(
            cmd,
            active_proc,
            env=_local_zmx_env(),
            cwd=eff_cwd,
        )
    except KeyboardInterrupt:
        _clear_kitty_remote()
        return 130

    _restore_tty_state(tty_fd, saved_termios, emit_cleanup=True)
    if _check_takeover_on_exit('local', ws_id, client_id, terminated):
        return 0
    _clear_kitty_remote()
    return (128 + abs(rc)) if rc < 0 else rc


def _check_takeover_on_exit(host: str, ws_id: str | None, client_id: str | None, terminated: list[bool]) -> bool:
    """If workspace was taken over by another client, emit `taken_over` signal and wait briefly."""
    if not (ws_id and client_id and os.environ.get('KITTY_WINDOW_ID')):
        return False
    try:
        cfg_dir = os.path.expanduser('~/.config/kitty')
        if cfg_dir not in sys.path:
            sys.path.insert(0, cfg_dir)
        _pkg_parent = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
        if _pkg_parent not in sys.path:
            sys.path.insert(0, _pkg_parent)
        from kitty_mux import mux as shpool_mux
        ok_o, data_o, _ = shpool_mux.get_workspace_owner(host, ws_id)
        srv_owner = (data_o.get('owner_client_id') or '').strip() if ok_o else ''
        if ok_o and data_o.get('exists') and srv_owner and srv_owner != client_id:
            owner_h = (data_o.get('owner_host') or '').strip() or 'another client'
            _emit_ctl_signal('taken_over', owner_h)
            for _ in range(50):
                if terminated[0]:
                    break
                time.sleep(0.1)
            return True
    except Exception:
        pass
    return False


def _restore_tty_state(tty_fd: int, saved_termios: list[Any] | None, *, emit_cleanup: bool = True) -> None:
    if saved_termios is not None and tty_fd >= 0:
        with suppress(termios.error, OSError):
            termios.tcsetattr(tty_fd, termios.TCSANOW, saved_termios)
    if emit_cleanup and sys.stdout.isatty():
        with suppress(OSError):
            sys.stdout.write(_TTY_CLEANUP_SEQ)
            sys.stdout.flush()


def _send_local_prefill_async(zmx_bin: str, eff_session: str, prefill_cmd: str) -> None:
    def _worker() -> None:
        zenv = _local_zmx_env()
        for _ in range(10):
            try:
                lr = subprocess.run(
                    [zmx_bin, 'list', '--short'],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=1.5,
                    env=zenv,
                    check=False,
                )
                if lr.returncode == 0 and eff_session in _parse_zmx_list_names(lr.stdout):
                    break
            except Exception:
                pass
            time.sleep(0.15)
        time.sleep(0.5)
        with suppress(Exception):
            subprocess.run(
                [zmx_bin, 'send', eff_session],
                input=prefill_cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2.0,
                env=zenv,
                check=False,
            )

    threading.Thread(target=_worker, daemon=True).start()


def _run_child_wait(
    cmd: list[str],
    active_proc: list[subprocess.Popen[Any] | None],
    *,
    env: dict[str, str] | None = None,
    cwd: str | None = None,
) -> int:
    prev_int = signal.signal(signal.SIGINT, lambda _s, _f: None)
    try:
        proc = subprocess.Popen(cmd, env=env, cwd=cwd)
        active_proc[0] = proc
        while True:
            try:
                return proc.wait()
            except InterruptedError:
                continue
    finally:
        active_proc[0] = None
        signal.signal(signal.SIGINT, prev_int)


def _run_child_wait_capture(
    cmd: list[str],
    active_proc: list[subprocess.Popen[Any] | None],
    *,
    env: dict[str, str] | None = None,
    cwd: str | None = None,
    passthrough_prompts: bool = True,
) -> tuple[int, str]:
    """Run interactive `ssh -t` capturing local SSH stderr into a bounded in-memory ring.

    Remote PTY stdout+stderr flows over `stdout`; local SSH diagnostics (`Broken pipe`,
    `Connection refused`, ProxyCommand logs) stay in the ring buffer instead of flooding
    the terminal, while interactive key/auth prompts still pass through immediately.
    Only call when the command cannot spawn a background `ControlPersist` master.
    """
    prev_int = signal.signal(signal.SIGINT, lambda _s, _f: None)
    lines: deque[str] = deque(maxlen=32)
    reader_t: threading.Thread | None = None
    try:
        proc = subprocess.Popen(cmd, env=env, cwd=cwd, stderr=subprocess.PIPE)
        active_proc[0] = proc
        err_stream = getattr(proc, 'stderr', None)
        if err_stream is not None:
            def _drain() -> None:
                try:
                    for raw_ln in err_stream:
                        txt = raw_ln.decode('utf-8', errors='replace')
                        stripped = txt.strip()
                        if stripped:
                            lines.append(stripped)
                            if passthrough_prompts and _is_interactive_stderr_line(stripped):
                                with suppress(OSError):
                                    sys.stderr.write(txt)
                                    sys.stderr.flush()
                except Exception:
                    pass
                finally:
                    with suppress(Exception):
                        err_stream.close()

            reader_t = threading.Thread(target=_drain, name='kitty-mux-ssh-stderr', daemon=True)
            reader_t.start()

        while True:
            try:
                rc = proc.wait()
                break
            except InterruptedError:
                continue
        if reader_t is not None:
            reader_t.join(timeout=0.08)
        err_detail = ssh_util._extract_concise_ssh_error('\n'.join(lines)) if lines else ''
        return (rc, err_detail)
    finally:
        active_proc[0] = None
        signal.signal(signal.SIGINT, prev_int)


def _self_code_mtime() -> float:
    best = 0.0
    for p in (
        __file__,
        getattr(ssh_util, '__file__', ''),
        getattr(var_schema, '__file__', ''),
        getattr(reconnect_ui, '__file__', ''),
    ):
        if not p:
            continue
        with suppress(OSError):
            mt = os.path.getmtime(p)
            if mt > best:
                best = mt
    return best


def _maybe_self_reexec(
    start_mtime: float,
    tty_fd: int,
    saved_termios: list[Any] | None,
    *,
    ui: reconnect_ui.AltScreenUI | None = None,
) -> None:
    """Re-exec `ssh.py` on reconnect if `ssh.py` / `ssh_util.py` / `reconnect_ui.py` was upgraded on disk."""
    if start_mtime <= 0.0 or not sys.argv:
        return
    try:
        if os.path.realpath(sys.argv[0]) != os.path.realpath(__file__):
            return
    except OSError:
        return
    if _self_code_mtime() <= start_mtime:
        return
    if ui is not None:
        ui.leave()
    _restore_tty_state(tty_fd, saved_termios, emit_cleanup=False)
    with suppress(OSError):
        sys.stdout.flush()
        sys.stderr.flush()
        os.execv(sys.executable, [sys.executable, *sys.argv])


def run_loop(
    host: str,
    session: str | None = 'main',
    auto: bool = False,
    remote_dir: str | None = None,
    once: bool = False,
    connect_timeout: int = 10,
    ws_id: str | None = None,
    client_id: str | None = None,
    exec_cmd: str | None = None,
    resurrect_cmd: str | None = None,
    prefill_cmd: str | None = None,
    auto_wake: bool = True,
) -> int:
    if _is_local_host(host):
        return _run_local_loop(
            session=session,
            auto=auto,
            remote_dir=remote_dir,
            ws_id=ws_id,
            client_id=client_id,
            exec_cmd=exec_cmd,
            resurrect_cmd=resurrect_cmd,
            prefill_cmd=prefill_cmd,
        )
    ssh_bin = _find_ssh()
    wol_cfg = _load_wol_config(host)
    can_wake = wol_cfg is not None

    # Auto-wake ONLY on explicit initial connect when permitted (never on background
    # reconnect retries, managed workspace panes with --no-auto-wake, or `# wol-auto no`).
    if can_wake and auto_wake and bool(wol_cfg.get('auto_wake', True)):
        _maybe_wake_host(host, ssh_bin, wol_cfg=wol_cfg, force=False)

    # F-4b: Cached remote ctl dir (probed inside the loop after ControlMaster bootstrap).
    remote_ctl_dir = _cached_remote_ctl_dir(host) if _resolve_local_ctl_sock(host)[0] else ''

    # F-4a: Never pre-resolve --auto via racy list-then-attach; allocate atomically inside remote script!
    label = session or 'auto'
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    tty_fd = sys.stdin.fileno() if sys.stdin.isatty() else -1
    stdout_fd = sys.stdout.fileno() if sys.stdout.isatty() else -1
    saved_termios: list[Any] | None = None
    if tty_fd >= 0:
        with suppress(termios.error, OSError):
            saved_termios = termios.tcgetattr(tty_fd)

    ui = reconnect_ui.AltScreenUI(stdout_fd if stdout_fd >= 0 else None, enabled=(is_tty and not once))

    active_proc: list[subprocess.Popen[Any] | None] = [None]
    terminated = [False]
    wake_flag = [False]
    winch_dirty = [False]

    def _on_term(sig: int, _frame: Any) -> None:
        terminated[0] = True
        p = active_proc[0]
        if p is not None and p.poll() is None:
            with suppress(OSError):
                p.terminate()
        raise SystemExit(128 + sig)

    def _on_wake(_sig: int, _frame: Any) -> None:
        wake_flag[0] = True

    def _on_winch(_sig: int, _frame: Any) -> None:
        winch_dirty[0] = True

    signal.signal(signal.SIGTERM, _on_term)
    with suppress(Exception):
        signal.signal(signal.SIGHUP, _on_term)
    with suppress(Exception):
        signal.signal(signal.SIGUSR2, _on_wake)
    if ui.enabled:
        with suppress(Exception):
            signal.signal(signal.SIGWINCH, _on_winch)

    attempt = 0
    backoff_idx = 0
    disconnect_since: float | None = None
    disconnect_since_ts = ''
    last_err_text = ''
    resurrect_pending = bool(resurrect_cmd)
    prefill_pending = bool(prefill_cmd)
    force_bootstrap = False
    auto_key = f'{os.getpid()}_{secrets.token_hex(4)}' if (auto and not session) else None
    start_code_mtime = _self_code_mtime()

    def _make_meta(att: int, *, was_reset: bool = False) -> str:
        parts: list[str] = []
        if disconnect_since_ts:
            parts.append(f'disconnected {disconnect_since_ts}')
        if att > 1:
            parts.append(f'attempt #{att}')
        if was_reset:
            parts.append('reset wedged SSH master')
        return ' · '.join(parts)

    def _tick_winch() -> None:
        if winch_dirty[0]:
            winch_dirty[0] = False
            ui.redraw()

    try:
        while not terminated[0]:
            attempt += 1
            wake_flag[0] = False
            eff_resurrect = resurrect_cmd if resurrect_pending else None
            eff_prefill = prefill_cmd if prefill_pending else None
            started = time.monotonic()

            cm_err = ['']

            def _on_cm_status(st: str, msg: str) -> None:
                if ui.active or st == 'prompt':
                    eff_st = 'connecting' if st == 'prompt' else st
                    ui.render(
                        host,
                        label,
                        eff_st,
                        headline=msg,
                        detail=last_err_text,
                        meta=_make_meta(attempt),
                        actions=_build_retry_actions(paused=False, can_wake=can_wake),
                        footer_cursor_below=(eff_st == 'connecting'),
                    )

            cm_ok, cm_rc = _ensure_control_master(
                ssh_bin,
                host,
                label,
                connect_timeout,
                active_proc,
                terminated,
                wake_flag,
                ignore_fail_cooldown=force_bootstrap,
                capture_stderr=ui.enabled,
                on_status=(_on_cm_status if ui.enabled else None),
                on_tick=(_tick_winch if ui.enabled else None),
                last_error=cm_err,
            )
            force_bootstrap = False
            cmd_err = ''
            if not cm_ok:
                rc = cm_rc
            else:
                # When ControlMaster is enabled for this host, attach strictly over the
                # already-established ControlMaster (`mux_only=True`) so a TOCTOU drop on
                # laptop wake can NEVER trigger concurrent standalone security-key taps.
                cm_cfg = _CM_CFG_CACHE.get((ssh_bin, host), {})
                use_mux_only = bool(cm_cfg.get('enabled'))
                if not remote_ctl_dir and _resolve_local_ctl_sock(host)[0]:
                    remote_ctl_dir = _ensure_remote_ctl_dir(ssh_bin, host, mux_only=use_mux_only)
                cmd = _build_ssh_cmd(
                    ssh_bin, host, session, auto, remote_dir, connect_timeout,
                    ws_id=ws_id, exec_cmd=exec_cmd, resurrect_cmd=eff_resurrect, prefill_cmd=eff_prefill,
                    auto_key=auto_key, remote_ctl_dir=remote_ctl_dir, mux_only=use_mux_only,
                    is_reconnect=(attempt > 1),
                )

                # Leave alt-screen cleanly right before interactive ssh+zmx attaches on main screen.
                ui.leave()
                _notify_kitty_attach()
                # Safe to pipe stderr only when cmd cannot spawn a background ControlPersist master.
                can_capture_cmd = ui.enabled and (
                    use_mux_only or (bool(cm_cfg.get('ok')) and not use_mux_only)
                )
                if can_capture_cmd:
                    rc, cmd_err = _run_child_wait_capture(cmd, active_proc)
                else:
                    rc = _run_child_wait(cmd, active_proc)
            elapsed = time.monotonic() - started

            # Non-255 exit: clean remote shell exit / detach (0..254) or signal kill (<0)
            if rc != 255 or once:
                ui.leave()
                _restore_tty_state(tty_fd, saved_termios, emit_cleanup=(rc == 255))
                if rc != 0 and (cmd_err or cm_err[0]):
                    with suppress(OSError):
                        sys.stderr.write(f'{cmd_err or cm_err[0]}\n')
                        sys.stderr.flush()
                resurrect_pending = False
                prefill_pending = False
                if rc == 0 and _check_takeover_on_exit(host, ws_id, client_id, terminated):
                    return 0
                _clear_kitty_remote()
                return (128 + abs(rc)) if rc < 0 else rc

            # Never emit TTY_CLEANUP_SEQ (which contains CSI ?1049l) while our alt-screen UI is active!
            _restore_tty_state(
                tty_fd,
                saved_termios,
                emit_cleanup=(not ui.active and not ui.enabled),
            )

            if elapsed >= STABLE_UPTIME_SECS:
                resurrect_pending = False
                prefill_pending = False
                backoff_idx = 0
                attempt = 1
                disconnect_since = None
                disconnect_since_ts = ''
                last_err_text = ''

            now_mono = time.monotonic()
            if disconnect_since is None:
                disconnect_since = now_mono
                disconnect_since_ts = time.strftime('%H:%M:%S')
            new_err = cmd_err or cm_err[0] or ssh_util.get_last_bootstrap_error(host)
            if new_err:
                last_err_text = new_err

            paused = (now_mono - disconnect_since) >= AUTO_RECONNECT_MAX_SECS
            base_delay = BACKOFF_SECS[min(backoff_idx, len(BACKOFF_SECS) - 1)]
            backoff_idx += 1

            was_reset = _reset_control_master(ssh_bin, host, force=False)
            if not ui.enabled and sys.stdout.isatty():
                ts = time.strftime('%H:%M:%S')
                note = f' {FG_TEAL}(reset wedged SSH master){RST}' if was_reset else ''
                sys.stdout.write(
                    f'\n{FG_OVERLAY0}── [{ts}] {FG_RED}SSH disconnected{FG_OVERLAY0} '
                    f'from {FG_TEXT}{host}{FG_OVERLAY0} ({label}){note} ──{RST}\n'
                )
                sys.stdout.flush()

            wait_delay: float | None = None if paused else (base_delay + random.uniform(0.0, 0.35))
            meta_str = _make_meta(attempt, was_reset=was_reset)
            action = _wait_for_retry(
                wait_delay,
                host,
                label,
                attempt,
                can_wake=can_wake,
                wake_flag=wake_flag,
                ui=ui,
                error_detail=last_err_text,
                meta=meta_str,
            )
            if action == 'quit':
                _clear_kitty_remote()
                return 0
            if action == 'wake':
                def _on_wake_status(st: str, msg: str) -> None:
                    if ui.enabled:
                        ui.render(
                            host,
                            label,
                            st,
                            headline=msg,
                            detail=last_err_text,
                            meta=meta_str,
                            actions=_build_retry_actions(paused=False, can_wake=can_wake),
                        )

                _maybe_wake_host(
                    host,
                    ssh_bin,
                    wol_cfg=wol_cfg,
                    force=True,
                    on_status=(_on_wake_status if ui.enabled else None),
                )
                _reset_control_master(ssh_bin, host, force=True)
                force_bootstrap = True
                backoff_idx, attempt, disconnect_since, disconnect_since_ts = 0, 1, None, ''
            elif action == 'reset':
                if ui.enabled:
                    ui.render(
                        host,
                        label,
                        'connecting',
                        headline=f'Resetting SSH ControlMaster for {host}…',
                        detail=last_err_text,
                        meta=meta_str,
                        actions=_build_retry_actions(paused=False, can_wake=can_wake),
                    )
                elif sys.stdout.isatty():
                    sys.stdout.write(
                        f'{FG_TEAL}↻{RST} {FG_SUBTEXT0}Resetting SSH ControlMaster for {host}…{RST}\n'
                    )
                    sys.stdout.flush()
                _reset_control_master(ssh_bin, host, force=True)
                force_bootstrap = True
                backoff_idx, attempt, disconnect_since, disconnect_since_ts = 0, 1, None, ''
            elif action == 'now':
                if ui.enabled:
                    ui.render(
                        host,
                        label,
                        'connecting',
                        headline=f'Reconnecting to {host}…',
                        detail=last_err_text,
                        meta=meta_str,
                        actions=_build_retry_actions(paused=False, can_wake=can_wake),
                    )
                if paused and can_wake:
                    _maybe_wake_host(
                        host,
                        ssh_bin,
                        wol_cfg=wol_cfg,
                        force=False,
                        on_status=(
                            (lambda st, msg: ui.render(
                                host, label, st, headline=msg, detail=last_err_text,
                                meta=meta_str, actions=_build_retry_actions(paused=False, can_wake=can_wake),
                            ))
                            if ui.enabled
                            else None
                        ),
                    )
                force_bootstrap = True
                backoff_idx, attempt, disconnect_since, disconnect_since_ts = 0, 1, None, ''
            if not once and not terminated[0]:
                _maybe_self_reexec(start_code_mtime, tty_fd, saved_termios, ui=ui)
    except KeyboardInterrupt:
        _clear_kitty_remote()
        return 130
    finally:
        ui.leave()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='shpool_ssh.py',
        description='Auto-reconnecting Kitty SSH wrapper for remote zmx sessions.',
        allow_abbrev=False,
    )
    parser.add_argument('-s', '--session', default=None, help='Remote shpool session name (default: main)')
    parser.add_argument('--auto', action='store_true', help='Auto-allocate a new shpool session (s1, s2, ...)')
    parser.add_argument('-d', '--dir', dest='remote_dir', default=None, help='Initial remote working directory')
    parser.add_argument('-1', '--once', action='store_true', help='Disable auto-reconnect on SSH drop')
    parser.add_argument('--connect-timeout', type=int, default=10, help='SSH ConnectTimeout in seconds (default: 10)')
    parser.add_argument('--ws-id', dest='ws_id', default=None, help='Workspace ID for takeover detection')
    parser.add_argument('--client-id', dest='client_id', default=None, help='Client lease ID for takeover detection')
    parser.add_argument('--exec-cmd', dest='exec_cmd', default=None, help='Command to exec as the zmx session root if session does not exist')
    parser.add_argument('--resurrect-cmd', dest='resurrect_cmd', default=None, help='Command to relaunch if zmx session does not exist')
    parser.add_argument('--prefill-cmd', dest='prefill_cmd', default=None, help='Command to prefill at prompt if zmx session does not exist')
    parser.add_argument('--no-auto-wake', dest='no_auto_wake', action='store_true', help='Do not automatically send Wake-on-LAN on initial connect (still allows [w] wake)')
    parser.add_argument('host', help='SSH host alias (e.g. devbox)')
    ns = parser.parse_args(argv)

    if not ssh_util.is_local_host(ns.host):
        try:
            ns.host = ssh_util.validate_host(ns.host)
        except ValueError as err:
            sys.stderr.write(f'kitty_mux ssh.py: {err}\n')
            return 2

    session = ns.session
    if not session and not ns.auto:
        session = 'main'

    return run_loop(
        host=ns.host,
        session=session,
        auto=ns.auto,
        remote_dir=ns.remote_dir,
        once=ns.once,
        connect_timeout=ns.connect_timeout,
        ws_id=ns.ws_id,
        client_id=ns.client_id,
        exec_cmd=ns.exec_cmd,
        resurrect_cmd=ns.resurrect_cmd,
        prefill_cmd=ns.prefill_cmd,
        auto_wake=not ns.no_auto_wake,
    )


if __name__ == '__main__':
    raise SystemExit(main())
