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
from contextlib import suppress
import fcntl
import fnmatch
import glob
import ipaddress
import os
import random
import re
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import termios
import time
import tty
from typing import Any

# Backoff schedule (seconds); resets to 1s whenever a session stays up >= STABLE_UPTIME_SECS
BACKOFF_SECS = (1, 2, 3, 5, 8, 10)
STABLE_UPTIME_SECS = 10.0
AUTO_RECONNECT_MAX_SECS = 180.0  # Give up auto-reconnecting after 3 minutes and wait for Enter
RESET_COOLDOWN_SECS = 5.0
DEFAULT_WOL_WAIT_SECS = 25.0
STATE_DIR = os.path.expanduser('~/.local/state/kitty')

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

# Safe cleanup if SSH drops mid-TUI (nvim, agy, etc.): disable mouse/paste/alt-screen/kitty-kbd
_TTY_CLEANUP_SEQ = (
    '\033[?1000l\033[?1002l\033[?1003l\033[?1006l'
    '\033[?2004l\033[?1049l\033[<u\033[?25h\033[0m'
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
    if sys.platform == 'darwin' and os.path.exists('/usr/local/bin/ssh'):
        return '/usr/local/bin/ssh'
    return shutil.which('ssh') or '/usr/bin/ssh'


def _is_local_host(host: str | None) -> bool:
    return bool(host and host.strip().lower() == 'local')


def _find_local_zmx() -> str | None:
    found = shutil.which('zmx')
    if found and os.access(found, os.X_OK):
        return found
    for cand in (
        os.path.expanduser('~/.local/bin/zmx'),
        os.path.expanduser('~/.cargo/bin/zmx'),
        '/opt/homebrew/bin/zmx',
        '/usr/local/bin/zmx',
        '/usr/bin/zmx',
    ):
        if os.path.exists(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _local_zmx_env() -> dict[str, str]:
    env = dict(os.environ)
    env['ZMX_NO_DETACH_KEY'] = '1'
    env['KMUX_MANAGED'] = '1'
    if sys.platform.startswith('linux'):
        env.setdefault('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')
    return env


def _parse_zmx_list_names(stdout: str) -> set[str]:
    names: set[str] = set()
    for line in stdout.splitlines():
        s = line.strip()
        if not s or s.startswith('no sessions found'):
            continue
        for tok in s.split():
            if tok.startswith('name='):
                val = tok[5:].strip()
                if val:
                    names.add(val)
                break
        else:
            first = s.split()[0]
            if first:
                names.add(first)
    return names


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
        sys.stdout.write(f'\033]1337;SetUserVar={key}={b64}\007')
        sys.stdout.flush()


def _tag_kitty_remote(host: str, session: str | None) -> None:
    _emit_kitty_user_var('shpool_host', host)
    if session:
        _emit_kitty_user_var('shpool_session', session)


def _clear_kitty_remote() -> None:
    for key in ('shpool_host', 'shpool_session', 'remote_cwd', 'remote_os', 'agent_status'):
        _emit_kitty_user_var(key, '')


def _sanitize_host_key(host: str) -> str:
    return ''.join(ch if ch.isalnum() or ch in '._-' else '_' for ch in host) or 'host'


def _unlink_dead_cm_sockets() -> list[str]:
    """Remove only dead/unconnectable ~/.ssh/cm-* Unix sockets; never disturb live masters."""
    ssh_dir = os.path.expanduser('~/.ssh')
    removed: list[str] = []
    if not os.path.isdir(ssh_dir):
        return removed
    with suppress(OSError):
        for entry in os.listdir(ssh_dir):
            if not entry.startswith('cm-'):
                continue
            full = os.path.join(ssh_dir, entry)
            alive = False
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(0.3)
                    s.connect(full)
                    alive = True
            except OSError:
                alive = False
            if not alive:
                with suppress(OSError):
                    os.unlink(full)
                    removed.append(entry)
    return removed


def _reset_control_master(ssh_bin: str, host: str, force: bool = False) -> bool:
    """Clean dead sockets; only issue `ssh -O exit` when forced or if master check hangs."""
    _unlink_dead_cm_sockets()

    if not force:
        # Probe whether the ControlMaster is responsive without killing a newly-healed one
        try:
            res = subprocess.run(
                [ssh_bin, '-O', 'check', host],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=1.5,
                check=False,
            )
            if res.returncode == 0:
                return False
            # Not running (non-zero) -> nothing wedged to kill
            return False
        except subprocess.TimeoutExpired:
            # ControlMaster socket is genuinely wedged; coordinate reset across concurrent panes
            pass
        except Exception:
            return False

    # Serialize resets per host so N reconnecting panes don't kill each other's fresh master
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    key = _sanitize_host_key(host)
    lock_path = os.path.join(STATE_DIR, f'ssh-reset-{key}.lock')
    stamp_path = os.path.join(STATE_DIR, f'ssh-reset-{key}.stamp')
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
                    [ssh_bin, '-O', 'exit', host],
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
                [ssh_bin, '-O', 'exit', host],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
                check=False,
            )
        _unlink_dead_cm_sockets()
        return True


def _resolve_auto_session(ssh_bin: str, host: str, prefix: str = 's') -> str | None:
    """Resolve next free `sN` session name if host is reachable, so reconnects stay on it."""
    try:
        res = subprocess.run(
            [
                ssh_bin, '-n', '-T',
                '-o', 'BatchMode=yes',
                '-o', 'ConnectTimeout=2',
                host,
                f'{REMOTE_ZMX} list --short',
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=2.5,
            check=False,
        )
        if res.returncode != 0:
            return None
        used = _parse_zmx_list_names(res.stdout)
        n = 1
        while f'{prefix}{n}' in used:
            n += 1
        return f'{prefix}{n}'
    except Exception:
        return None


def _build_ssh_cmd(
    ssh_bin: str,
    host: str,
    session: str | None,
    auto: bool,
    remote_dir: str | None,
    connect_timeout: int,
    ws_id: str | None = None,
    resurrect_cmd: str | None = None,
    prefill_cmd: str | None = None,
) -> list[str]:
    cmd = [ssh_bin, '-t']
    if connect_timeout > 0:
        cmd.append(f'-oConnectTimeout={connect_timeout}')

    # Forward host-scoped Kitty ctl Unix socket when running inside Kitty
    ctl_remote_sock = ''
    try:
        import glob as _glob
        import hashlib as _hashlib
        clean_h = re.sub(r'[^a-zA-Z0-9._-]', '_', (host or '').strip())
        if len(clean_h) > 36:
            clean_h = f'{clean_h[:27]}_{_hashlib.sha256(host.encode("utf-8")).hexdigest()[:8]}'
        state_dir = os.path.expanduser('~/.local/state/kitty')
        local_ctl_sock = ''
        listen_on = os.environ.get('KITTY_LISTEN_ON', '')
        m_pid = re.search(r'kitty-(\d+)$', listen_on)
        if m_pid:
            cand = os.path.join(state_dir, f'kmux-ctl-{m_pid.group(1)}-{clean_h}.sock')
            if os.path.exists(cand):
                local_ctl_sock = cand
        if not local_ctl_sock:
            cands = sorted(_glob.glob(os.path.join(state_dir, f'kmux-ctl-*-{clean_h}.sock')))
            if cands:
                local_ctl_sock = cands[-1]
        if local_ctl_sock and os.path.exists(local_ctl_sock):
            ctl_remote_sock = f'/tmp/kmux-ctl-{os.getpid()}-{int(time.time())}.sock'
            cmd.extend(['-o', 'ExitOnForwardFailure=no', '-R', f'{ctl_remote_sock}:{local_ctl_sock}'])
    except Exception:
        ctl_remote_sock = ''

    cmd.append(host)

    eff_sess = session or 'main'
    labels = f'managed_by=kmux ws_id={ws_id}' if ws_id else 'managed_by=kmux'
    env_parts = [
        f'KITTY_SSH_HOST={shlex.quote(host)}',
        'TERM=xterm-kitty',
        'COLORTERM=truecolor',
        'ZMX_NO_DETACH_KEY=1',
        'KMUX_MANAGED=1',
        f'KMUX_SESSION={shlex.quote(eff_sess)}',
        f'KMUX_LABELS={shlex.quote(labels)}',
    ]
    if ws_id:
        env_parts.append(f'KMUX_WS_ID={shlex.quote(ws_id)}')
    if remote_dir:
        env_parts.append(f'KMUX_TARGET_DIR={shlex.quote(remote_dir)}')
    if resurrect_cmd:
        env_parts.append(f'KMUX_RESURRECT_CMD={shlex.quote(resurrect_cmd)}')
    elif prefill_cmd:
        env_parts.append(f'KMUX_PREFILL_CMD={shlex.quote(prefill_cmd)}')

    ctl_setup = ''
    if ctl_remote_sock:
        q_rs = shlex.quote(ctl_remote_sock)
        ctl_setup = (
            f'chmod 600 {q_rs} 2>/dev/null || true; '
            f'mkdir -p "$XDG_RUNTIME_DIR" 2>/dev/null || true; '
            f'ln -sfn {q_rs} "$XDG_RUNTIME_DIR/kmux-ctl.sock" 2>/dev/null || true; '
            'export KMUX_CTL_SOCK="$XDG_RUNTIME_DIR/kmux-ctl.sock"; '
        )

    remote_script = (
        'export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"; '
        f'{ctl_setup}'
        '[ -n "${KMUX_TARGET_DIR:-}" ] && cd "$KMUX_TARGET_DIR" 2>/dev/null || true; '
        'for b in "$(command -v zmx 2>/dev/null)" "$HOME/.local/bin/zmx" "$HOME/.cargo/bin/zmx" /opt/homebrew/bin/zmx /usr/local/bin/zmx /usr/bin/zmx; do '
        'if [ -x "$b" ]; then '
        'if [ -n "${KMUX_RESURRECT_CMD:-}" ] && ! "$b" list --short 2>/dev/null | grep -Fxq "$KMUX_SESSION"; then '
        'sh_bin="${SHELL:-/bin/bash}"; '
        'case "${sh_bin##*/}" in '
        'fish) exec "$b" attach --labels "$KMUX_LABELS" "$KMUX_SESSION" "$sh_bin" -i -c \'eval $argv[1]; exec fish -l\' -- "$KMUX_RESURRECT_CMD" ;; '
        '*) exec "$b" attach --labels "$KMUX_LABELS" "$KMUX_SESSION" "$sh_bin" -i -c \'eval "$1"; exec "${SHELL:-/bin/bash}" -l\' _ "$KMUX_RESURRECT_CMD" ;; '
        'esac; '
        'fi; '
        'if [ -n "${KMUX_PREFILL_CMD:-}" ] && ! "$b" list --short 2>/dev/null | grep -Fxq "$KMUX_SESSION"; then '
        '(for _i in 1 2 3 4 5 6 7 8 9 10; do "$b" list --short 2>/dev/null | grep -Fxq "$KMUX_SESSION" && break; sleep 0.15; done; sleep 0.5; printf "%s" "$KMUX_PREFILL_CMD" | "$b" send "$KMUX_SESSION") >/dev/null 2>&1 & '
        'fi; '
        'exec "$b" attach --labels "$KMUX_LABELS" "$KMUX_SESSION"; '
        'fi; '
        'done; echo "zmx not found" >&2; exit 127'
    )
    cmd.append('env ' + ' '.join(env_parts) + ' sh -c ' + shlex.quote(remote_script))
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

    return {
        'mac': mac,
        'broadcast': broadcast,
        'ip': ip,
        'mdns': mdns,
        'port': port,
        'wait_secs': wait_secs,
    }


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
        try:
            res = subprocess.run(
                [ssh_bin, '-O', 'check', host],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=0.8,
                check=False,
            )
            if res.returncode == 0:
                return False
        except Exception:
            pass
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
    is_tty = (not quiet) and sys.stdout.isatty()
    last_shown = -1

    while time.monotonic() < deadline:
        elapsed = time.monotonic() - started
        if not resent and elapsed >= 5.0:
            _send_wol_packet(mac, broadcast)
            resent = True

        secs = int(elapsed)
        if is_tty and secs != last_shown:
            last_shown = secs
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
            if is_tty:
                total = time.monotonic() - started
                sys.stdout.write(
                    f'\r\033[K{FG_TEAL}✓{RST} {FG_TEXT}{host}{FG_SUBTEXT0} is awake ({total:.1f}s){RST}\n'
                )
                sys.stdout.flush()
            return True
        time.sleep(0.3)

    if is_tty:
        sys.stdout.write(
            f'\r\033[K{FG_YELLOW}⚠{RST} {FG_SUBTEXT0}{host} did not respond within {int(wait_secs)}s{RST}\n'
        )
        sys.stdout.flush()
    return True


def _wait_for_retry(
    delay: float | None,
    host: str,
    label: str,
    attempt: int,
    can_wake: bool = False,
    wake_flag: list[bool] | None = None,
) -> str:
    """Interactive countdown (or indefinite wait when delay is None).

    Returns 'retry' | 'now' | 'all' | 'wake' | 'reset' | 'quit'.
    """
    if not sys.stdin.isatty():
        if delay is None:
            return 'quit'
        time.sleep(delay)
        return 'retry'

    fd = sys.stdin.fileno()
    orig = None
    with suppress(termios.error, OSError):
        orig = termios.tcgetattr(fd)
        tty.setcbreak(fd)
        attrs = termios.tcgetattr(fd)
        attrs[3] &= ~termios.ECHO
        termios.tcsetattr(fd, termios.TCSANOW, attrs)

    deadline = (time.monotonic() + delay) if delay is not None else None
    last_shown = -1
    wake_hint = f'[{FG_TEXT}w{FG_OVERLAY0}] wake  ' if can_wake else ''
    all_hint = f'[{FG_TEXT}a{FG_OVERLAY0}] all panes  ' if os.environ.get('KITTY_WINDOW_ID') else ''
    wait_marker = os.path.join(STATE_DIR, f'ssh-wait-{os.getpid()}')
    with suppress(OSError):
        os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
        with open(wait_marker, 'w', encoding='utf-8') as mf:
            mf.write(host)
    try:
        if deadline is None:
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

        while True:
            if wake_flag and wake_flag[0]:
                wake_flag[0] = False
                sys.stdout.write('\r\033[K')
                sys.stdout.flush()
                return 'now'

            timeout: float | None = 0.15
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    sys.stdout.write('\r\033[K')
                    sys.stdout.flush()
                    return 'retry'

                secs = max(1, int(rem + 0.999))
                if secs != last_shown:
                    last_shown = secs
                    attempt_str = f' (attempt #{attempt})' if attempt > 1 else ''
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

            try:
                r, _, _ = select.select([fd], [], [], timeout)
            except InterruptedError:
                continue
            if not r:
                continue

            raw = os.read(fd, 32)
            if not raw:
                return 'quit'
            if raw in (b'\r', b'\n', b' '):
                sys.stdout.write('\r\033[K')
                sys.stdout.flush()
                return 'now'
            if raw in (b'a', b'A') and os.environ.get('KITTY_WINDOW_ID'):
                sys.stdout.write(
                    f'\r\033[K{FG_TEAL}↻{RST} {FG_SUBTEXT0}Reconnecting all panes for {FG_TEXT}{host}{FG_SUBTEXT0}…{RST}'
                )
                sys.stdout.flush()
                triggered_rc = False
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
                        triggered_rc = (res_rc.returncode == 0)
                if not triggered_rc:
                    _emit_kitty_user_var('kmux_reconnect_host', host)
                # Stay in wait loop so SIGUSR2 wakes this pane (and user can still press Enter/q)
                deadline = None
                continue
            if can_wake and raw in (b'w', b'W'):
                sys.stdout.write('\r\033[K')
                sys.stdout.flush()
                return 'wake'
            if raw in (b'r', b'R'):
                sys.stdout.write('\r\033[K')
                sys.stdout.flush()
                return 'reset'
            if raw in (b'q', b'Q', b'\x03', b'\x04'):
                sys.stdout.write('\r\033[K')
                sys.stdout.flush()
                return 'quit'
    finally:
        with suppress(OSError):
            if os.path.exists(wait_marker):
                os.unlink(wait_marker)
        if orig is not None:
            with suppress(termios.error, OSError):
                termios.tcsetattr(fd, termios.TCSANOW, orig)


def _run_local_loop(
    session: str | None = 'main',
    auto: bool = False,
    remote_dir: str | None = None,
    ws_id: str | None = None,
    client_id: str | None = None,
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

    _tag_kitty_remote('local', eff_session)
    labels = f'managed_by=kmux ws_id={ws_id}' if ws_id else 'managed_by=kmux'
    cmd = [zmx_bin, 'attach', '--labels', labels, eff_session]
    pending_local_prefill = ''
    if resurrect_cmd or prefill_cmd:
        already_live = False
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
            already_live = False
        if not already_live:
            if resurrect_cmd:
                sh_bin = os.environ.get('SHELL') or '/bin/bash'
                if os.path.basename(sh_bin) == 'fish':
                    cmd.extend([sh_bin, '-i', '-c', 'eval $argv[1]; exec fish -l', '--', resurrect_cmd])
                else:
                    cmd.extend([sh_bin, '-i', '-c', 'eval "$1"; exec "${SHELL:-/bin/bash}" -l', '_', resurrect_cmd])
            elif prefill_cmd:
                pending_local_prefill = prefill_cmd

    if pending_local_prefill:
        import threading as _threading

        def _send_local_prefill() -> None:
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
                    input=pending_local_prefill,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=2.0,
                    env=zenv,
                    check=False,
                )

        _threading.Thread(target=_send_local_prefill, daemon=True).start()

    prev_int = signal.signal(signal.SIGINT, _ignore_sigint_in_parent)
    rc = 0
    try:
        proc = subprocess.Popen(
            cmd,
            env=_local_zmx_env(),
            cwd=remote_dir if (remote_dir and os.path.isdir(remote_dir)) else None,
        )
        active_proc[0] = proc
        while True:
            try:
                rc = proc.wait()
                break
            except InterruptedError:
                continue
    except KeyboardInterrupt:
        _clear_kitty_remote()
        return 130
    finally:
        active_proc[0] = None
        signal.signal(signal.SIGINT, prev_int)

    if saved_termios is not None and tty_fd >= 0:
        with suppress(termios.error, OSError):
            termios.tcsetattr(tty_fd, termios.TCSANOW, saved_termios)
    if sys.stdout.isatty():
        with suppress(OSError):
            sys.stdout.write(_TTY_CLEANUP_SEQ)
            sys.stdout.flush()

    if ws_id and client_id and os.environ.get('KITTY_WINDOW_ID'):
        try:
            cfg_dir = os.path.expanduser('~/.config/kitty')
            if cfg_dir not in sys.path:
                sys.path.insert(0, cfg_dir)
            _pkg_parent = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
            if _pkg_parent not in sys.path:
                sys.path.insert(0, _pkg_parent)
            from kitty_mux import mux as shpool_mux
            ok_o, data_o, _ = shpool_mux.get_workspace_owner('local', ws_id)
            srv_owner = (data_o.get('owner_client_id') or '').strip() if ok_o else ''
            if ok_o and data_o.get('exists') and srv_owner and srv_owner != client_id:
                owner_h = (data_o.get('owner_host') or '').strip() or 'another client'
                _emit_kitty_user_var('shpool_taken_over', owner_h)
                for _ in range(50):
                    if terminated[0]:
                        break
                    time.sleep(0.1)
                return 0
        except Exception:
            pass

    _clear_kitty_remote()
    if rc < 0:
        return 128 + abs(rc)
    return rc


def run_loop(
    host: str,
    session: str | None = 'main',
    auto: bool = False,
    remote_dir: str | None = None,
    once: bool = False,
    connect_timeout: int = 10,
    ws_id: str | None = None,
    client_id: str | None = None,
    resurrect_cmd: str | None = None,
    prefill_cmd: str | None = None,
) -> int:
    if _is_local_host(host):
        return _run_local_loop(
            session=session,
            auto=auto,
            remote_dir=remote_dir,
            ws_id=ws_id,
            client_id=client_id,
            resurrect_cmd=resurrect_cmd,
            prefill_cmd=prefill_cmd,
        )
    kitten_bin = _find_kitten()
    ssh_bin = _find_ssh()
    wol_cfg = _load_wol_config(host)
    can_wake = wol_cfg is not None

    # Auto-wake ONLY on explicit initial connect (never on background reconnect retries)
    if can_wake:
        _maybe_wake_host(host, ssh_bin, wol_cfg=wol_cfg, force=False)

    if auto and not session:
        resolved = _resolve_auto_session(ssh_bin, host)
        if resolved:
            session = resolved
            auto = False

    label = session or 'auto'
    tty_fd = sys.stdin.fileno() if sys.stdin.isatty() else -1
    saved_termios: list[Any] | None = None
    if tty_fd >= 0:
        with suppress(termios.error, OSError):
            saved_termios = termios.tcgetattr(tty_fd)

    active_proc: list[subprocess.Popen[Any] | None] = [None]
    terminated = [False]
    wake_flag = [False]

    def _on_term(sig: int, _frame: Any) -> None:
        terminated[0] = True
        p = active_proc[0]
        if p is not None and p.poll() is None:
            with suppress(OSError):
                p.terminate()
        raise SystemExit(128 + sig)

    def _on_wake(_sig: int, _frame: Any) -> None:
        wake_flag[0] = True

    def _ignore_sigint_in_parent(_sig: int, _frame: Any) -> None:
        # Python handler resets to SIG_DFL in child across execve, so Ctrl+C reaches kitten ssh
        pass

    signal.signal(signal.SIGTERM, _on_term)
    with suppress(Exception):
        signal.signal(signal.SIGHUP, _on_term)
    with suppress(Exception):
        signal.signal(signal.SIGUSR2, _on_wake)

    attempt = 0
    backoff_idx = 0
    disconnect_since: float | None = None

    try:
        while not terminated[0]:
            attempt += 1
            wake_flag[0] = False
            _tag_kitty_remote(host, session)
            eff_resurrect = resurrect_cmd if attempt == 1 else None
            eff_prefill = prefill_cmd if attempt == 1 else None
            cmd = _build_ssh_cmd(
                ssh_bin, host, session, auto, remote_dir, connect_timeout,
                ws_id=ws_id, resurrect_cmd=eff_resurrect, prefill_cmd=eff_prefill,
            )

            if attempt > 1 and sys.stdout.isatty():
                sys.stdout.write(
                    f'{FG_BLUE}↻{RST} {FG_SUBTEXT0}Connecting to {FG_TEXT}{host}{FG_SUBTEXT0} ({label})…{RST}\n'
                )
                sys.stdout.flush()

            started = time.monotonic()
            prev_int = signal.signal(signal.SIGINT, _ignore_sigint_in_parent)
            rc = 0
            try:
                proc = subprocess.Popen(cmd)
                active_proc[0] = proc
                while True:
                    try:
                        rc = proc.wait()
                        break
                    except InterruptedError:
                        continue
            finally:
                active_proc[0] = None
                signal.signal(signal.SIGINT, prev_int)

            elapsed = time.monotonic() - started

            # Restore local TTY state in case SSH dropped mid-TUI (nvim, agy, etc.)
            if saved_termios is not None and tty_fd >= 0:
                with suppress(termios.error, OSError):
                    termios.tcsetattr(tty_fd, termios.TCSANOW, saved_termios)
            if sys.stdout.isatty() and rc == 255:
                with suppress(OSError):
                    sys.stdout.write(_TTY_CLEANUP_SEQ)
                    sys.stdout.flush()

            # Non-255 exit: clean remote shell exit / detach (0..254) or signal kill (<0)
            if rc != 255 or once:
                if rc == 0 and ws_id and client_id and os.environ.get('KITTY_WINDOW_ID'):
                    # Check if this exit was actually an eviction by another client taking over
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
                            _emit_kitty_user_var('shpool_taken_over', owner_h)
                            # Keep this pane alive briefly so Kitty's watcher replaces the OS window
                            # with the 'Taken over' screen instead of closing the OS window.
                            for _ in range(50):
                                if terminated[0]:
                                    break
                                time.sleep(0.1)
                            return 0
                    except Exception:
                        pass
                _clear_kitty_remote()
                if rc < 0:
                    return 128 + abs(rc)
                return rc

            # SSH dropped or unreachable (exit 255): reset backoff after stable connections
            if elapsed >= STABLE_UPTIME_SECS:
                backoff_idx = 0
                attempt = 1
                disconnect_since = None

            now_mono = time.monotonic()
            if disconnect_since is None:
                disconnect_since = now_mono
            paused = (now_mono - disconnect_since) >= AUTO_RECONNECT_MAX_SECS

            base_delay = BACKOFF_SECS[min(backoff_idx, len(BACKOFF_SECS) - 1)]
            backoff_idx += 1

            # Clean dead ControlMaster sockets (or a wedged master with per-host lock/cooldown)
            was_reset = _reset_control_master(ssh_bin, host, force=False)

            if sys.stdout.isatty():
                ts = time.strftime('%H:%M:%S')
                note = f' {FG_TEAL}(reset wedged SSH master){RST}' if was_reset else ''
                sys.stdout.write(
                    f'\n{FG_OVERLAY0}── [{ts}] {FG_RED}SSH disconnected{FG_OVERLAY0} '
                    f'from {FG_TEXT}{host}{FG_OVERLAY0} ({label}){note} ──{RST}\n'
                )
                sys.stdout.flush()

            wait_delay: float | None = None if paused else (base_delay + random.uniform(0.0, 0.35))
            action = _wait_for_retry(wait_delay, host, label, attempt, can_wake=can_wake, wake_flag=wake_flag)
            if action == 'quit':
                _clear_kitty_remote()
                return 0
            if action == 'wake':
                _maybe_wake_host(host, ssh_bin, wol_cfg=wol_cfg, force=True)
                _reset_control_master(ssh_bin, host, force=True)
                backoff_idx = 0
                attempt = 1
                disconnect_since = None
            elif action == 'reset':
                if sys.stdout.isatty():
                    sys.stdout.write(
                        f'{FG_TEAL}↻{RST} {FG_SUBTEXT0}Resetting SSH ControlMaster for {host}…{RST}\n'
                    )
                    sys.stdout.flush()
                _reset_control_master(ssh_bin, host, force=True)
                backoff_idx = 0
                attempt = 1
                disconnect_since = None
            elif action == 'now':
                if paused and can_wake:
                    _maybe_wake_host(host, ssh_bin, wol_cfg=wol_cfg, force=False)
                backoff_idx = 0
                attempt = 1
                disconnect_since = None

            # If started with --auto and previously unreachable, try resolving session now
            if auto and not session:
                resolved = _resolve_auto_session(ssh_bin, host)
                if resolved:
                    session = resolved
                    label = session
                    auto = False
    except KeyboardInterrupt:
        _clear_kitty_remote()
        return 130
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='shpool_ssh.py',
        description='Auto-reconnecting Kitty SSH wrapper for remote shpool sessions.',
    )
    parser.add_argument('-s', '--session', default=None, help='Remote shpool session name (default: main)')
    parser.add_argument('--auto', action='store_true', help='Auto-allocate a new shpool session (s1, s2, ...)')
    parser.add_argument('-d', '--dir', dest='remote_dir', default=None, help='Initial remote working directory')
    parser.add_argument('-1', '--once', action='store_true', help='Disable auto-reconnect on SSH drop')
    parser.add_argument('--connect-timeout', type=int, default=10, help='SSH ConnectTimeout in seconds (default: 10)')
    parser.add_argument('--ws-id', dest='ws_id', default=None, help='Workspace ID for takeover detection')
    parser.add_argument('--client-id', dest='client_id', default=None, help='Client lease ID for takeover detection')
    parser.add_argument('--resurrect-cmd', dest='resurrect_cmd', default=None, help='Command to relaunch if zmx session does not exist')
    parser.add_argument('--prefill-cmd', dest='prefill_cmd', default=None, help='Command to prefill at prompt if zmx session does not exist')
    parser.add_argument('host', help='SSH host alias (e.g. devbox)')
    ns = parser.parse_args(argv)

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
        resurrect_cmd=ns.resurrect_cmd,
        prefill_cmd=ns.prefill_cmd,
    )


if __name__ == '__main__':
    raise SystemExit(main())
