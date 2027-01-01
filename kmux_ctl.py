#!/usr/bin/env python3
"""kmux — Server-side CLI, raw-SSH attach picker & Kitty UI bridge for kitty-mux.

0-RTT local server-side commands (work headless, even when detached; pass --host HOST to target another host via Kitty):
  kmux [attach|a] [query] [--all] [--once] [--no-preview]
  kmux ls [--all] [--with-status] [--host HOST] [--json]
  kmux capture <session> [--host HOST] [--ansi] [--screen] [--scrollback N] [--lines N]
  kmux send <session> [--host HOST] [--no-enter] <text...>
  kmux wait <session> [--host HOST] [--timeout SECS]

Kitty UI bridge commands (over SSH-forwarded Unix socket; cross-host opt-in via [ctl] in kitty_mux.toml):
  kmux hosts [--json]
  kmux ping [--host HOST] [--json]
  kmux new-tab [--host HOST] [--location after|before|first|last] [--target SESSION] [--cwd DIR] [--title TITLE]
               [--ephemeral] [--dont-take-focus] [--wait] [-- CMD...]
  kmux split [--host HOST] [--dir left|right|up|down] [--edge top|bottom|left|right] [--bias PCT]
             [--tab-bias] [--zoom] [--target SESSION] [--cwd DIR] [--title TITLE]
             [--dont-take-focus] [--ephemeral] [--wait] [-- CMD...]
  kmux overlay [--host HOST] [--columns N|P%] [--lines N|P%] [--cwd DIR] [--title TITLE]
               [--in-pane | --in-tab] [--ephemeral] [--wait] [-- CMD...]
  kmux focus <session_or_ws> [--host HOST]
  kmux close [session] [--host HOST]
  kmux set-var <key> <value> [--target SESSION] [--host HOST]
  kmux screenshot [target] [--host HOST] [--tab] [--tab-bar] [-o PATH] [--max-width N | --scale F] [--focus]
  kmux tunnel open (--to-local PORT [--local-port 0|N] | --to-remote PORT [--remote-port 0|N]) [--ttl DUR] [--label TEXT] [--wait] [--host HOST] [--json]
  kmux tunnel ls [--host HOST] [--json]
  kmux tunnel extend <id> [--ttl DUR] [--host HOST] [--json]
  kmux tunnel close [id] [--all] [--host HOST] [--json]
"""

from __future__ import annotations

import argparse
import base64
from contextlib import suppress
import fcntl
import glob
import json
import math
import os
import re
import select
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
from typing import Any
import unicodedata
import urllib.parse

KMUX_CTL_VERSION = '11'
_DEFAULT_RPC_MAX_RESPONSE_BYTES = 1048576
_CAPTURE_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_SCREENSHOT_MAX_RESPONSE_BYTES = 32 * 1024 * 1024
_STATUS_RPC_TIMEOUT_SECS = 2.5

# Durable per-session pane vars persisted server-side so badges & notification
# state survive Kitty restarts, workspace reattach, and headless background updates.
PERSISTED_PANE_VARS: frozenset[str] = frozenset((
    'pin_icon',
    'pin_badge',
    'tab_badge',
    'notify_priority',
    'notify_suppress',
    'notify_always',
    'tab_name',
))
_SESS_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.@:-]{0,127}$')


def _workspaces_dir() -> str:
    override = (os.environ.get('KITTY_MUX_WORKSPACES_DIR') or '').strip()
    if override:
        return os.path.expanduser(override)
    return os.path.expanduser('~/.local/state/kitty-mux/workspaces')


def _pane_vars_dir() -> str:
    override = (os.environ.get('KITTY_MUX_PANE_VARS_DIR') or '').strip()
    if override:
        return os.path.expanduser(override)
    return os.path.expanduser('~/.local/state/kitty-mux/pane-vars')


def persist_pane_vars(
    session: str,
    updates: dict[str, str],
    *,
    pane_vars_dir: str | None = None,
) -> bool:
    """Atomically apply one or more durable pane-var updates to `pane-vars/<session>.json`."""
    sess = (session or '').strip()
    if not sess or sess.isdigit() or not _SESS_NAME_RE.match(sess) or not isinstance(updates, dict):
        return False
    filtered: dict[str, str] = {}
    for raw_k, raw_v in updates.items():
        k = (str(raw_k) if raw_k is not None else '').strip()
        if k in PERSISTED_PANE_VARS:
            filtered[k] = '' if raw_v is None else str(raw_v)
    if not filtered:
        return False
    pdir = os.path.expanduser(pane_vars_dir) if pane_vars_dir else _pane_vars_dir()
    try:
        os.makedirs(pdir, mode=0o700, exist_ok=True)
        with suppress(OSError):
            os.chmod(pdir, 0o700)
        lock_path = os.path.join(pdir, '.lock')
        target_path = os.path.join(pdir, f'{sess}.json')
        with open(lock_path, 'a+', encoding='utf-8') as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            cur: dict[str, str] = {}
            if os.path.isfile(target_path):
                with suppress(OSError, ValueError, TypeError):
                    with open(target_path, encoding='utf-8') as f:
                        raw = json.load(f)
                    if isinstance(raw, dict):
                        cur = {
                            str(rk): str(rv)
                            for rk, rv in raw.items()
                            if rk in PERSISTED_PANE_VARS and isinstance(rv, str) and rv
                        }
            for k, val in filtered.items():
                if val:
                    cur[k] = val
                else:
                    cur.pop(k, None)
            if cur:
                tmp_path = f'{target_path}.{os.getpid()}.tmp'
                fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                try:
                    with os.fdopen(fd, 'w', encoding='utf-8') as tf:
                        json.dump(cur, tf, separators=(',', ':'))
                    os.replace(tmp_path, target_path)
                except Exception:
                    with suppress(OSError):
                        os.unlink(tmp_path)
                    raise
            else:
                with suppress(FileNotFoundError, OSError):
                    os.unlink(target_path)
        return True
    except Exception:
        return False


def _persist_pane_var(session: str, key: str, value: str) -> None:
    """Atomically record a durable pane var in `~/.local/state/kitty-mux/pane-vars/<session>.json`."""
    persist_pane_vars(session, {key: value})


def _find_zmx() -> str:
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
    return 'zmx'


def _zmx_env() -> dict[str, str]:
    env = dict(os.environ)
    env['ZMX_NO_DETACH_KEY'] = '1'
    if sys.platform.startswith('linux'):
        env.setdefault('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')
    return env


def _kitty_state_dir() -> str:
    override = (os.environ.get('KITTY_MUX_STATE_DIR') or '').strip()
    if override:
        return os.path.expanduser(override)
    return os.path.expanduser('~/.local/state/kitty')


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


def _candidate_ctl_socks() -> list[str]:
    """Return candidate ctl socket paths ordered best-first (newest mtime + int PID, never cross-instance when KITTY_PID is live)."""
    cands: list[str] = []
    seen: set[str] = set()

    def _add(p: str) -> None:
        if p and p not in seen and os.path.exists(p):
            seen.add(p)
            cands.append(p)

    env_sock = (os.environ.get('KMUX_CTL_SOCK') or '').strip()
    if env_sock:
        _add(env_sock)
    runtime_dir = os.environ.get('XDG_RUNTIME_DIR') or (f'/run/user/{os.getuid()}' if sys.platform.startswith('linux') else '')
    if runtime_dir:
        _add(os.path.join(runtime_dir, 'kmux-ctl.sock'))
    # P1-2: Per-user 0700 ctl socket directory (used by ssh.py RemoteForward)
    home_ctl_dir = os.path.expanduser('~/.local/state/kitty-mux/ctl')
    _add(os.path.join(home_ctl_dir, 'kmux-ctl.sock'))
    # Fallback to direct forwarded socket files if the kmux-ctl.sock symlink is missing/dangling
    remote_socks: list[tuple[float, str]] = []
    for p in glob.glob(os.path.join(home_ctl_dir, 'kmux-ctl-*.sock')):
        try:
            st = os.stat(p)
            if stat.S_ISSOCK(st.st_mode):
                remote_socks.append((st.st_mtime, p))
        except OSError:
            continue
    for _mt, p in sorted(remote_socks, reverse=True):
        _add(p)

    # Local Kitty fallback: when KITTY_PID / KITTY_LISTEN_ON identifies a LIVE Kitty instance,
    # NEVER silently fall through to another Kitty instance's socket (D-4).
    # If that PID has exited (e.g. local zmx shell after Kitty restart), treat the env as stale
    # and fall through to the newest-mtime local socket (E-6c).
    kitty_state = _kitty_state_dir()
    kpid = (os.environ.get('KITTY_PID') or '').strip()
    if not kpid.isdigit():
        import re as _re
        m = _re.search(r'kitty-(\d+)$', os.environ.get('KITTY_LISTEN_ON', ''))
        kpid = m.group(1) if m else ''
    if kpid.isdigit() and _pid_alive(int(kpid)):
        _add(os.path.join(kitty_state, f'kmux-ctl-{kpid}-local.sock'))
        return cands

    local_socks = glob.glob(os.path.join(kitty_state, 'kmux-ctl-*-local.sock'))

    def _sort_key(p: str) -> tuple[float, int]:
        try:
            mt = os.path.getmtime(p)
        except OSError:
            mt = 0.0
        base = os.path.basename(p)
        parts = base.split('-')
        pid_num = int(parts[2]) if len(parts) >= 4 and parts[2].isdigit() else 0
        return (mt, pid_num)

    for p in sorted(local_socks, key=_sort_key, reverse=True):
        _add(p)
    return cands


def _default_ctl_sock() -> str:
    cands = _candidate_ctl_socks()
    if cands:
        return cands[0]
    env_sock = (os.environ.get('KMUX_CTL_SOCK') or '').strip()
    if env_sock:
        return env_sock
    runtime_dir = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
    return os.path.join(runtime_dir, 'kmux-ctl.sock')


def _rpc_call(
    req: dict[str, Any],
    timeout: float = 18.0,
    sock_path: str = '',
    *,
    max_response_bytes: int = _DEFAULT_RPC_MAX_RESPONSE_BYTES,
) -> dict[str, Any]:
    paths_list = [sock_path] if sock_path else _candidate_ctl_socks()
    if not paths_list:
        return {'ok': False, 'error': f'kmux-ctl socket not found ({_default_ctl_sock()})'}
    req = dict(req)
    pane_tok = (os.environ.get('KMUX_PANE_TOKEN') or '').strip()
    if pane_tok and 'caller_token' not in req:
        req['caller_token'] = pane_tok
    if 'caller_session' not in req:
        cur_sess = (
            os.environ.get('ZMX_SESSION')
            or os.environ.get('KMUX_SESSION')
            or os.environ.get('SHPOOL_SESSION')
            or ''
        ).strip()
        if cur_sess:
            req['caller_session'] = cur_sess
    if 'caller_ws_id' not in req:
        cur_ws = (os.environ.get('KMUX_WS_ID') or '').strip()
        if cur_ws:
            req['caller_ws_id'] = cur_ws
    # Inside an os-panel overlay, KMUX_CALLER_WID points to the originating workspace pane.
    # Otherwise, only send KITTY_WINDOW_ID when neither pane_token nor zmx session is present (D-3).
    if 'caller_wid' not in req:
        ov_caller = (os.environ.get('KMUX_CALLER_WID') or '').strip()
        if ov_caller.isdigit():
            req['caller_wid'] = int(ov_caller)
            req['caller_wid_from_overlay'] = True
        elif not req.get('caller_token') and not req.get('caller_session'):
            cwid = (os.environ.get('KITTY_WINDOW_ID') or '').strip()
            if cwid.isdigit():
                req['caller_wid'] = int(cwid)

    raw = (json.dumps(req, separators=(',', ':')) + '\n').encode('utf-8')
    op_name = str(req.get('op') or '')
    idempotent = op_name in ('ping', 'set_var', 'hosts', 'ls', 'capture', 'tunnel_ls')
    dedup_paths: list[str] = []
    seen_real: set[str] = set()
    for p in paths_list:
        if not os.path.exists(p):
            continue
        rp = os.path.realpath(p)
        if rp in seen_real:
            continue
        seen_real.add(rp)
        dedup_paths.append(p)
    last_err = 'no reachable kmux-ctl socket'
    for idx, path in enumerate(dedup_paths):
        has_more = idx + 1 < len(dedup_paths)
        fallback_cap = 5.0 if op_name in ('hosts', 'ls', 'capture') else 2.0
        eff_timeout = min(timeout, fallback_cap) if (idempotent and has_more) else timeout
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(eff_timeout)
            try:
                s.connect(path)
            except OSError as err:
                # Only fall through to next candidate socket on connect() failure (D-4)
                last_err = f'{path}: {err}'
                continue
            try:
                s.sendall(raw)
                chunks: list[bytes] = []
                total_bytes = 0
                recv_size = 65536 if max_response_bytes > _DEFAULT_RPC_MAX_RESPONSE_BYTES else 4096
                while total_bytes < max_response_bytes:
                    chunk = s.recv(recv_size)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total_bytes += len(chunk)
                    if b'\n' in chunk:
                        break
                buf = b''.join(chunks)
            except OSError as err:
                if idempotent and has_more:
                    last_err = f'{path}: {err}'
                    continue
                return {'ok': False, 'error': f'{path}: {err}'}
            if total_bytes >= max_response_bytes and b'\n' not in buf:
                return {'ok': False, 'error': f'response exceeded {max_response_bytes} bytes'}
            line = buf.split(b'\n', 1)[0].decode('utf-8', errors='replace').strip()
            if not line:
                if idempotent and has_more:
                    last_err = f'{path}: empty response from Kitty'
                    continue
                return {'ok': False, 'error': 'empty response from Kitty'}
            data = json.loads(line)
            return data if isinstance(data, dict) else {'ok': True, 'result': data}
        except Exception as err:
            return {'ok': False, 'error': str(err)}
        finally:
            try:
                s.close()
            except OSError:
                pass
    return {'ok': False, 'error': last_err}


def _parse_zmx_cwd_value(raw: str | None) -> str:
    """Normalize a `zmx list` `cwd=` field (plain path or `file://host/path` URI)."""
    s = (raw or '').strip()
    if not s:
        return ''
    if s.startswith('file://'):
        parsed = urllib.parse.urlparse(s)
        s = urllib.parse.unquote(parsed.path or '')
    return s if s.startswith('/') else ''


def _parse_lsof_cwd_output(stdout: str) -> dict[int, str]:
    """Parse `lsof -n -P -a -p <pids> -d cwd -Fn` output into `{pid: cwd_path}`."""
    out: dict[int, str] = {}
    cur_pid: int | None = None
    in_cwd = False
    for line in (stdout or '').splitlines():
        if not line:
            continue
        tag = line[0]
        val = line[1:]
        if tag == 'p':
            cur_pid = int(val) if val.isdigit() else None
            in_cwd = False
        elif tag == 'f':
            in_cwd = (val == 'cwd')
        elif tag == 'n' and cur_pid is not None and in_cwd:
            if val.startswith('/'):
                out[cur_pid] = val
            in_cwd = False
    return out


def _parse_ps_procs_output(stdout: str) -> dict[int, tuple[int, int, int, str]]:
    """Parse `ps -ax -o pid=,ppid=,pgid=,tpgid=,args=` into `{pid: (ppid, pgid, tpgid, args)}`."""
    procs: dict[int, tuple[int, int, int, str]] = {}
    for raw_line in (stdout or '').splitlines():
        s = raw_line.strip()
        if not s:
            continue
        parts = s.split(None, 4)
        if len(parts) < 4:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
            pgid = int(parts[2])
            tpgid = int(parts[3])
        except ValueError:
            continue
        args_str = parts[4].strip() if len(parts) > 4 else ''
        procs[pid] = (ppid, pgid, tpgid, args_str)
    return procs


def _comm_from_ps_args(raw_args: str) -> str:
    s = (raw_args or '').strip()
    if not s:
        return ''
    try:
        argv = shlex.split(s)
    except ValueError:
        argv = s.split()
    if not argv:
        return ''
    return os.path.basename(argv[0].lstrip('-'))


def _zmx_list_map(
    *,
    zmx_bin: str | None = None,
    zmx_env: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    bin_path = zmx_bin or _find_zmx()
    if not bin_path:
        return {}
    try:
        res = subprocess.run(
            [bin_path, 'list'],
            capture_output=True,
            text=True,
            timeout=3,
            env=(zmx_env if zmx_env is not None else _zmx_env()),
            check=False,
        )
        if res.returncode != 0:
            return {}
        out: dict[str, dict[str, Any]] = {}
        for line in res.stdout.splitlines():
            s = line.strip()
            if not s or s.startswith('no sessions found'):
                continue
            kv: dict[str, str] = {}
            tokens = s.split('\t') if '\t' in s else s.split()
            for tok in tokens:
                if '=' in tok:
                    raw_k, v = tok.split('=', 1)
                    k_parts = raw_k.split()
                    if k_parts:
                        kv[k_parts[-1]] = v.strip()
            name = (kv.get('name') or kv.get('session_name') or '').strip()
            if not name:
                continue
            try:
                clients = int(kv.get('clients', '0'))
            except ValueError:
                clients = 0
            out[name] = {
                'clients': clients,
                'attached': clients > 0,
                'pid': kv.get('pid', ''),
                'cmd': kv.get('cmd', ''),
                'cwd': _parse_zmx_cwd_value(kv.get('cwd')),
            }
        return out
    except Exception:
        return {}


def _proc_session_info_macos(live: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Best-effort macOS/BSD process scan using `ps` + `lsof` for live zmx sessions."""
    by_sess: dict[str, dict[str, Any]] = {}
    pairs: list[tuple[int, str]] = []
    for sess, info in (live or {}).items():
        fallback_cwd = str(info.get('cwd') or '')
        if fallback_cwd:
            by_sess[sess] = {'pid': 0, 'cwd': fallback_cwd, 'cmd': ''}
        try:
            spid = int(info.get('pid') or 0)
        except (TypeError, ValueError):
            spid = 0
        if spid > 0:
            pairs.append((spid, sess))
    if not pairs:
        return by_sess

    procs: dict[int, tuple[int, int, int, str]] = {}
    ps_bin = '/bin/ps' if os.path.exists('/bin/ps') else (shutil.which('ps') or '')
    if ps_bin:
        try:
            pres = subprocess.run(
                [ps_bin, '-ax', '-o', 'pid=,ppid=,pgid=,tpgid=,args='],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if pres.returncode == 0 and pres.stdout:
                procs = _parse_ps_procs_output(pres.stdout)
        except Exception:
            pass

    resolved_fg: dict[str, tuple[int, str]] = {}
    lsof_pids: list[int] = []
    seen_pids: set[int] = set()

    def _add_lsof_pid(p: int) -> None:
        if p > 0 and p not in seen_pids:
            seen_pids.add(p)
            lsof_pids.append(p)

    for spid, sess in pairs:
        _add_lsof_pid(spid)
        sst = procs.get(spid)
        if sst is None:
            resolved_fg[sess] = (spid, '')
            continue
        _ppid, spgrp, tpgid, s_args = sst
        fg_pid = spid
        fg_args = s_args
        if tpgid > 0 and tpgid != spgrp and tpgid != spid:
            cands = [pid for pid, (_pp, pg, _tg, _a) in procs.items() if pg == tpgid and pid != spid]
            if cands:
                direct = [pid for pid in cands if procs[pid][0] == spid]
                if direct:
                    fg_pid = min(direct)
                elif tpgid in cands:
                    fg_pid = tpgid
                else:
                    fg_pid = min(cands)
                fg_args = procs[fg_pid][3]
        _add_lsof_pid(fg_pid)
        resolved_fg[sess] = (fg_pid, _comm_from_ps_args(fg_args))

    pid_cwds: dict[int, str] = {}
    lsof_bin = '/usr/sbin/lsof' if os.path.exists('/usr/sbin/lsof') else (shutil.which('lsof') or '')
    if lsof_bin and lsof_pids:
        try:
            lres = subprocess.run(
                [lsof_bin, '-n', '-P', '-a', '-p', ','.join(str(p) for p in lsof_pids), '-d', 'cwd', '-Fn'],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if lres.stdout:
                pid_cwds = _parse_lsof_cwd_output(lres.stdout)
        except Exception:
            pass

    for spid, sess in pairs:
        fg_pid, fg_cmd = resolved_fg.get(sess, (spid, ''))
        fallback_cwd = str((live.get(sess) or {}).get('cwd') or '')
        cwd = pid_cwds.get(fg_pid) or pid_cwds.get(spid) or fallback_cwd
        by_sess[sess] = {'pid': fg_pid, 'cwd': cwd, 'cmd': fg_cmd}
    return by_sess


def _read_fuse_mountpoints(mounts_path: str = '/proc/mounts') -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    try:
        with open(mounts_path, encoding='utf-8', errors='replace') as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3:
                    continue
                fstype = parts[2]
                if fstype != 'fuse' and not fstype.startswith('fuse.'):
                    continue
                mp = parts[1].replace('\\040', ' ').replace('\\011', '\t').replace('\\134', '\\').rstrip('/')
                if mp and mp.startswith('/') and mp not in seen:
                    seen.add(mp)
                    out.append(mp)
    except OSError:
        return ()
    return tuple(out)


def _proc_session_info_linux(
    live: dict[str, dict[str, Any]],
    *,
    proc_root: str = '/proc',
) -> dict[str, dict[str, Any]]:
    """Resolve Linux zmx session `{pid, cwd, cmd}` from shell PID + terminal `tpgid`.

    Preferring the live shell PID's foreground process group avoids misattributing
    unrelated child processes spawned by detached background daemons that inherited
    `ZMX_SESSION` from whichever pane first started the daemon.
    """
    by_sess: dict[str, dict[str, Any]] = {}
    pairs: list[tuple[int, str]] = []
    missing_pid = False
    for sess, info in (live or {}).items():
        fallback_cwd = str(info.get('cwd') or '')
        if fallback_cwd:
            by_sess[sess] = {'pid': 0, 'cwd': fallback_cwd, 'cmd': ''}
        try:
            spid = int(info.get('pid') or 0)
        except (TypeError, ValueError):
            spid = 0
        if spid > 0:
            pairs.append((spid, sess))
        else:
            missing_pid = True

    try:
        entries = os.listdir(proc_root)
    except OSError:
        return by_sess

    # pid -> (ppid, pgrp, tty_nr, tpgid)
    procs: dict[int, tuple[int, int, int, int]] = {}
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(os.path.join(proc_root, entry, 'stat'), encoding='utf-8', errors='replace') as f:
                raw = f.read()
            rp = raw.rfind(')')
            if rp < 0:
                continue
            fields = raw[rp + 2:].split()
            if len(fields) < 6:
                continue
            procs[int(entry)] = (int(fields[1]), int(fields[2]), int(fields[4]), int(fields[5]))
        except (OSError, ValueError):
            continue

    fuse_mounts: tuple[str, ...] | None = None

    def _read_cwd(pid: int) -> str:
        nonlocal fuse_mounts
        pdir = os.path.join(proc_root, str(pid))
        try:
            cwd = os.readlink(os.path.join(pdir, 'cwd'))
            if cwd.startswith('/') and not cwd.endswith(' (deleted)') and not os.path.isdir(cwd):
                if fuse_mounts is None:
                    fuse_mounts = _read_fuse_mountpoints()
                for mp in fuse_mounts:
                    cand = f'{mp}{cwd}'
                    if os.path.isdir(cand):
                        return cand
            return cwd
        except OSError:
            return ''

    def _read_comm(pid: int) -> str:
        try:
            with open(os.path.join(proc_root, str(pid), 'comm'), encoding='utf-8', errors='replace') as f:
                return f.read().strip()
        except OSError:
            return ''

    resolved_from_live: set[str] = set()
    for spid, sess in pairs:
        sst = procs.get(spid)
        if sst is None:
            continue
        _sppid, spgrp, stty_nr, tpgid = sst
        fg_pid = spid
        if tpgid > 0 and tpgid != spgrp and tpgid != spid:
            cands = [
                pid
                for pid, (_pp, pg, tty_nr, _tg) in procs.items()
                if pg == tpgid and pid != spid and (stty_nr == 0 or tty_nr == stty_nr)
            ]
            if cands:
                direct = [pid for pid in cands if procs[pid][0] == spid]
                if direct:
                    fg_pid = min(direct)
                elif tpgid in cands:
                    fg_pid = tpgid
                else:
                    fg_pid = min(cands)
        fallback_cwd = str((live.get(sess) or {}).get('cwd') or '')
        cwd = _read_cwd(fg_pid) or _read_cwd(spid) or fallback_cwd
        cmd = _read_comm(fg_pid) or _read_comm(spid)
        by_sess[sess] = {'pid': fg_pid, 'cwd': cwd, 'cmd': cmd}
        resolved_from_live.add(sess)

    # Fallback scan for older zmx versions omitting `pid=` (or empty `live`),
    # skipping detached daemon processes with no controlling terminal (`tty_nr == 0`).
    if not live or missing_pid:
        uid = os.getuid()
        for entry in entries:
            if not entry.isdigit():
                continue
            pid = int(entry)
            pst = procs.get(pid)
            if pst is not None and pst[2] == 0:
                continue
            pdir = os.path.join(proc_root, entry)
            env_p = os.path.join(pdir, 'environ')
            try:
                st = os.stat(env_p)
                if st.st_uid != uid:
                    continue
                with open(env_p, 'rb') as f:
                    raw_env = f.read()
            except OSError:
                continue
            sess = ''
            for part in raw_env.split(b'\x00'):
                if part.startswith(b'ZMX_SESSION='):
                    sess = part[12:].decode('utf-8', errors='ignore').strip()
                    break
            if not sess or sess in resolved_from_live:
                continue
            cwd = _read_cwd(pid)
            cmd = _read_comm(pid)
            prev = by_sess.get(sess)
            if prev is None or pid > prev['pid']:
                by_sess[sess] = {'pid': pid, 'cwd': cwd, 'cmd': cmd}
    return by_sess


def _proc_session_info(live: dict[str, dict[str, Any]] | None = None) -> dict[str, dict[str, Any]]:
    """Best-effort scan mapping ZMX_SESSION -> {pid, cwd, cmd} (Linux `/proc` + macOS `ps`/`lsof`)."""
    resolved_live = live if live is not None else _zmx_list_map()
    if not os.path.isdir('/proc'):
        return _proc_session_info_macos(resolved_live)
    return _proc_session_info_linux(resolved_live)


def _target_host_from_args(args: argparse.Namespace) -> str:
    return (
        str(getattr(args, 'host', '') or '').strip()
        or str(getattr(args, 'global_host', '') or '').strip()
    )


def _with_target_host(req: dict[str, Any], target_host: str) -> dict[str, Any]:
    if target_host:
        req = dict(req)
        req['target_host'] = target_host
    return req


def collect_local_panes(
    *,
    include_all: bool = False,
    cur_sess: str = '',
    cur_ws: str = '',
    zmx_bin: str | None = None,
    zmx_env: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Collect local workspace/zmx pane rows (shared by `kmux ls` and `ctl_server`)."""
    live = _zmx_list_map(zmx_bin=zmx_bin, zmx_env=zmx_env)
    proc_info = _proc_session_info(live)
    eff_sess = (cur_sess or '').strip()
    eff_ws = (cur_ws or '').strip()
    if not eff_ws and eff_sess.startswith('kmux_'):
        parts = eff_sess.split('_')
        if len(parts) >= 3:
            eff_ws = parts[1]

    rows: list[dict[str, Any]] = []
    ws_dir = _workspaces_dir()
    if os.path.isdir(ws_dir):
        for p in sorted(glob.glob(os.path.join(ws_dir, '*.json'))):
            try:
                with open(p, encoding='utf-8') as f:
                    d = json.load(f)
            except Exception:
                continue
            ws_id = str(d.get('id') or os.path.splitext(os.path.basename(p))[0])
            if not include_all and eff_ws and ws_id != eff_ws:
                continue
            ws_name = str(d.get('name') or ws_id)
            active_tidx = int(d.get('active_tab_idx') or 0)
            for tidx, tab in enumerate(d.get('tabs') or []):
                active_pid = tab.get('active_pane_id')
                for pn in tab.get('panes') or []:
                    sess = str(pn.get('shpool_session') or '').strip()
                    if not sess:
                        continue
                    linfo = live.get(sess) or {}
                    pinfo = proc_info.get(sess) or {}
                    try:
                        shell_pid = int(linfo.get('pid') or 0)
                    except (TypeError, ValueError):
                        shell_pid = 0
                    rows.append({
                        'ws_id': ws_id,
                        'ws_name': ws_name,
                        'tab_idx': tidx,
                        'tab_title': str(tab.get('title') or ''),
                        'pane_id': pn.get('id'),
                        'session': sess,
                        'cwd': pinfo.get('cwd') or str(linfo.get('cwd') or '') or str(pn.get('cwd') or ''),
                        'shell_pid': shell_pid,
                        'fg_cmd': pinfo.get('cmd') or str(linfo.get('cmd') or ''),
                        'fg_pid': pinfo.get('pid') or 0,
                        'live': sess in live,
                        'attached': bool(linfo.get('attached')),
                        'is_current': bool(eff_sess and sess == eff_sess),
                        'is_active_tab': (tidx == active_tidx),
                        'is_active_pane': (pn.get('id') == active_pid),
                    })
    return rows


def _print_pane_rows(rows: list[dict[str, Any]]) -> None:
    if not rows:
        print('No panes found.')
        return
    for r in rows:
        mark = '*' if r.get('is_current') else ' '
        st = 'attached' if r.get('attached') else ('detached' if r.get('live') else 'stopped')
        ident = str(r.get('target') or r.get('session') or (f"win:{r.get('window_id')}" if r.get('window_id') else '-'))
        ws_name = str(r.get('ws_name') or r.get('ws_id') or '-')
        tidx = int(r.get('tab_idx') or 0) + 1
        fg_cmd = str(r.get('fg_cmd') or '-')
        cwd = str(r.get('cwd') or '')
        ps = r.get('program_status')
        ps_str = ''
        if isinstance(ps, dict) and ps.get('state'):
            pstate = str(ps.get('state') or '')
            pkind = str(ps.get('kind') or '')
            ptitle = str(ps.get('title') or '')
            tag = f'{pstate}:{pkind}' if pkind else pstate
            ps_str = f'  [{tag}: {ptitle}]' if ptitle else f'  [{tag}]'
        print(f"{mark} {ws_name}[{tidx}]  {ident:<16}  {fg_cmd:<14}  {st:<8}  {cwd}{ps_str}")


def _fetch_live_program_status_map(timeout: float = _STATUS_RPC_TIMEOUT_SECS) -> dict[str, dict[str, Any]]:
    """Best-effort fetch of `{session: program_status}` from Kitty over `$KMUX_CTL_SOCK`."""
    try:
        res = _rpc_call(
            {'op': 'ls', 'windows_only': True},
            timeout=timeout,
            max_response_bytes=_CAPTURE_MAX_RESPONSE_BYTES,
        )
    except Exception:
        return {}
    if not isinstance(res, dict) or not res.get('ok'):
        return {}
    items = res.get('windows')
    if not isinstance(items, list):
        items = res.get('panes')
    if not isinstance(items, list):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        sess = str(item.get('session') or '').strip()
        ps = item.get('program_status')
        if not sess or not isinstance(ps, dict) or not ps.get('state'):
            continue
        if sess not in out:
            out[sess] = ps
    return out


def cmd_ls(args: argparse.Namespace) -> int:
    target_host = _target_host_from_args(args)
    if target_host:
        req = _with_target_host({'op': 'ls', 'all': bool(args.all)}, target_host)
        res = _rpc_call(req, timeout=20.0, max_response_bytes=_CAPTURE_MAX_RESPONSE_BYTES)
        if not res.get('ok'):
            return _print_rpc_result(res, args.json)
        if args.json:
            print(json.dumps(res, indent=2))
            return 0
        panes = res.get('panes')
        _print_pane_rows(panes if isinstance(panes, list) else [])
        return 0

    cur_sess = (os.environ.get('ZMX_SESSION') or os.environ.get('KMUX_SESSION') or '').strip()
    cur_ws = (os.environ.get('KMUX_WS_ID') or '').strip()
    want_status = bool(getattr(args, 'with_status', False))
    ps_holder: dict[str, dict[str, Any]] = {}
    ps_thread: threading.Thread | None = None
    if want_status:
        def _load_status() -> None:
            ps_holder.update(_fetch_live_program_status_map(timeout=_STATUS_RPC_TIMEOUT_SECS))
        ps_thread = threading.Thread(target=_load_status, name='kmux-ls-status', daemon=True)
        ps_thread.start()

    rows = collect_local_panes(include_all=bool(args.all), cur_sess=cur_sess, cur_ws=cur_ws)

    if ps_thread is not None:
        ps_thread.join()
        if ps_holder:
            for row in rows:
                if not row.get('live', True):
                    continue
                sess = str(row.get('session') or '').strip()
                ps = ps_holder.get(sess) if sess else None
                if ps is not None:
                    row['program_status'] = ps

    if args.json:
        print(json.dumps({'ok': True, 'panes': rows}, indent=2))
        return 0

    _print_pane_rows(rows)
    return 0


def cmd_capture(args: argparse.Namespace) -> int:
    target_host = _target_host_from_args(args)
    if target_host:
        req: dict[str, Any] = _with_target_host({
            'op': 'capture',
            'target': args.session,
            'ansi': bool(args.ansi),
            'screen': bool(args.screen),
            'lines': int(args.lines or 0),
        }, target_host)
        if args.scrollback is not None:
            req['scrollback'] = int(args.scrollback)
        res = _rpc_call(req, timeout=25.0, max_response_bytes=_CAPTURE_MAX_RESPONSE_BYTES)
        if not res.get('ok'):
            sys.stderr.write(f"kmux: {res.get('error', 'capture failed')}\n")
            return 1
        sys.stdout.write(str(res.get('output') or ''))
        return 0

    zmx_cmd = [_find_zmx(), 'history', args.session]
    if args.ansi:
        zmx_cmd.append('--vt')
    if args.screen:
        zmx_cmd.append('--screen')
    if args.scrollback is not None:
        zmx_cmd.extend(['--scrollback', str(args.scrollback)])
    res = subprocess.run(zmx_cmd, capture_output=True, text=True, env=_zmx_env(), check=False)
    if res.returncode != 0:
        sys.stderr.write(res.stderr or f'zmx history failed ({res.returncode})\n')
        return res.returncode
    out = res.stdout
    if args.lines and args.lines > 0:
        out = '\n'.join(out.splitlines()[-args.lines:]) + '\n'
    sys.stdout.write(out)
    return 0


def cmd_send(args: argparse.Namespace) -> int:
    if args.text:
        payload = ' '.join(args.text).encode('utf-8')
        if not args.no_enter:
            payload += b'\r'
    else:
        payload = sys.stdin.buffer.read()

    target_host = _target_host_from_args(args)
    if target_host:
        req = _with_target_host({
            'op': 'send',
            'target': args.session,
            'data_b64': base64.b64encode(payload).decode('ascii'),
        }, target_host)
        res = _rpc_call(req, timeout=20.0)
        if not res.get('ok'):
            sys.stderr.write(f"kmux: {res.get('error', 'send failed')}\n")
            return 1
        return 0

    zmx_cmd = [_find_zmx(), 'send', args.session]
    res = subprocess.run(zmx_cmd, input=payload, capture_output=True, env=_zmx_env(), check=False)
    if res.returncode != 0:
        err = res.stderr.decode('utf-8', errors='replace') if res.stderr else ''
        sys.stderr.write(err or f'zmx send failed ({res.returncode})\n')
        return res.returncode
    return 0


def cmd_wait(args: argparse.Namespace) -> int:
    target_host = _target_host_from_args(args)
    timeout_opt = getattr(args, 'timeout', None)
    if target_host:
        req: dict[str, Any] = _with_target_host({'op': 'wait', 'target': args.session}, target_host)
        if timeout_opt is not None:
            req['timeout'] = float(timeout_opt)
        rpc_timeout = (float(timeout_opt) + 15.0) if timeout_opt is not None else 315.0
        res = _rpc_call(req, timeout=rpc_timeout)
        if not res.get('ok'):
            sys.stderr.write(f"kmux: {res.get('error', 'wait failed')}\n")
            code = res.get('exit_code')
            if isinstance(code, int) and not isinstance(code, bool) and code != 0:
                return code
            return 124 if res.get('timed_out') else 1
        return 0

    run_kwargs: dict[str, Any] = {'env': _zmx_env(), 'check': False}
    if timeout_opt is not None:
        run_kwargs['timeout'] = float(timeout_opt)
    try:
        res = subprocess.run([_find_zmx(), 'wait', args.session], **run_kwargs)
        return res.returncode
    except subprocess.TimeoutExpired:
        sys.stderr.write('kmux: wait timed out\n')
        return 124


# --- Interactive raw-SSH workspace/tab/pane attach picker (`kmux attach`) ---

def _load_pane_vars_map(pane_vars_dir: str | None = None) -> dict[str, dict[str, str]]:
    """Load persisted per-session pane vars (`pin_icon`, `pin_badge`, `tab_badge`, `tab_name`)."""
    pdir = os.path.expanduser(pane_vars_dir) if pane_vars_dir else _pane_vars_dir()
    if not os.path.isdir(pdir):
        return {}
    out: dict[str, dict[str, str]] = {}
    for p in glob.glob(os.path.join(pdir, '*.json')):
        sess = os.path.splitext(os.path.basename(p))[0]
        if not sess or sess.startswith('.'):
            continue
        try:
            with open(p, encoding='utf-8') as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                out[sess] = {
                    str(k): str(v)
                    for k, v in raw.items()
                    if k in PERSISTED_PANE_VARS and isinstance(v, str) and v
                }
        except Exception:
            continue
    return out


_SHELL_NAMES: frozenset[str] = frozenset(('bash', 'zsh', 'fish', 'sh', 'dash', 'ksh', 'csh', 'tcsh', 'ash'))


def _cmd_label(raw_cmd: str) -> str:
    s = (raw_cmd or '').strip()
    if not s:
        return ''
    try:
        toks = shlex.split(s)
    except ValueError:
        toks = s.split()
    if not toks:
        return ''
    # Skip leading env assignments or `exec`
    idx = 0
    while idx < len(toks) and (toks[idx] == 'exec' or ('=' in toks[idx] and not toks[idx].startswith('-'))):
        idx += 1
    if idx >= len(toks):
        return ''
    return os.path.basename(toks[idx].lstrip('-'))


def _is_generic_cwd(path: str) -> bool:
    s = (path or '').strip().rstrip('/')
    if not s or s in ('/', '~', '/tmp', '/var/tmp'):
        return True
    home = os.path.expanduser('~').rstrip('/')
    return bool(home and s == home)


def _friendly_dir_name(path: str, *, common_leaves: set[str] | frozenset[str] = ()) -> str:
    s = (path or '').strip()
    if not s:
        return ''
    home = os.path.expanduser('~').rstrip('/')
    norm = s.rstrip('/')
    if not norm:
        return '/'
    if home and norm == home:
        return '~'
    leaf = os.path.basename(norm) or norm
    if common_leaves and leaf in common_leaves:
        parent = os.path.basename(os.path.dirname(norm).rstrip('/'))
        if parent and parent not in ('/', 'home', 'Users', 'cloud', 'src', 'work'):
            return parent
    return leaf


def _short_attach_cwd(path: str, max_len: int = 34) -> str:
    s = (path or '').strip()
    if not s:
        return ''
    home = os.path.expanduser('~').rstrip('/')
    if home and (s == home or s.startswith(home + '/')):
        s = '~' + s[len(home):]
    if len(s) <= max_len:
        return s
    parts = [p for p in s.split('/') if p]
    if len(parts) >= 2:
        tail = f'…/{parts[-2]}/{parts[-1]}'
        if len(tail) <= max_len:
            return tail
    return '…' + s[-(max_len - 1):]


def _collect_attach_entries(*, include_all: bool = False) -> list[dict[str, Any]]:
    """Build ordered workspace/tab/pane entries + unmanaged live zmx sessions for `kmux attach`."""
    live = _zmx_list_map()
    proc_info = _proc_session_info(live)
    pvars_map = _load_pane_vars_map()
    cur_sess = (os.environ.get('ZMX_SESSION') or os.environ.get('KMUX_SESSION') or '').strip()

    ws_records: list[tuple[str, str, dict[str, Any]]] = []
    ws_dir = _workspaces_dir()
    if os.path.isdir(ws_dir):
        for p in sorted(glob.glob(os.path.join(ws_dir, '*.json'))):
            try:
                with open(p, encoding='utf-8') as f:
                    d = json.load(f)
            except Exception:
                continue
            if not isinstance(d, dict):
                continue
            ws_id = str(d.get('id') or os.path.splitext(os.path.basename(p))[0]).strip()
            ws_name = str(d.get('name') or ws_id).strip()
            ws_records.append((ws_name.lower(), ws_id, d))
    ws_records.sort(key=lambda item: (item[0], item[1]))

    entries: list[dict[str, Any]] = []
    seen_sessions: set[str] = set()

    for _sort_name, ws_id, d in ws_records:
        ws_name = str(d.get('name') or ws_id).strip()
        active_tidx = int(d.get('active_tab_idx') or 0)
        for tidx, tab in enumerate(d.get('tabs') or []):
            if not isinstance(tab, dict):
                continue
            active_pid = tab.get('active_pane_id')
            tab_panes = [pn for pn in (tab.get('panes') or []) if isinstance(pn, dict)]
            visible_panes_in_tab = [
                pn for pn in tab_panes
                if str(pn.get('shpool_session') or '').strip()
                and (include_all or (not (pn.get('aux') or pn.get('aux_role')) and str(pn.get('shpool_session') or '').strip() in live))
            ]
            pane_count = len(visible_panes_in_tab)
            for pidx, pn in enumerate(tab_panes):
                sess = str(pn.get('shpool_session') or '').strip()
                if not sess or sess in seen_sessions:
                    continue
                seen_sessions.add(sess)
                is_aux = bool(pn.get('aux') or pn.get('aux_role'))
                is_live = sess in live
                if not include_all and (is_aux or not is_live):
                    continue
                linfo = live.get(sess) or {}
                pinfo = proc_info.get(sess) or {}
                pv = pvars_map.get(sess) or {}
                raw_cwd = str(pinfo.get('cwd') or linfo.get('cwd') or pn.get('cwd') or '').strip()
                pin_icon = str(pv.get('pin_icon') or pn.get('pin_icon') or '').strip()
                pin_badge = str(pv.get('pin_badge') or '').strip()
                tab_badge = str(pv.get('tab_badge') or '').strip()
                manifest_cmd = _cmd_label(str(pn.get('cmd') or pn.get('exec_cmd') or ''))
                live_fg = str(pinfo.get('cmd') or linfo.get('cmd') or '').strip()
                fg_cmd = manifest_cmd if (manifest_cmd and (not live_fg or live_fg.lower() in _SHELL_NAMES)) else live_fg
                explicit_title = (
                    str(pv.get('tab_name') or '').strip()
                    or str(tab.get('title') or '').strip()
                    or str(pn.get('title') or '').strip()
                )
                entries.append({
                    'ws_id': ws_id,
                    'ws_name': ws_name,
                    'managed': True,
                    'tab_idx': tidx,
                    'tab_num': tidx + 1,
                    'pane_idx': pidx,
                    'pane_count': max(1, pane_count),
                    'tab_title': explicit_title,
                    '_explicit_title': bool(explicit_title),
                    '_manifest_cmd': manifest_cmd,
                    'session': sess,
                    'cwd': raw_cwd,
                    'short_cwd': _short_attach_cwd(raw_cwd),
                    'fg_cmd': fg_cmd,
                    'pin_icon': pin_icon,
                    'pin_badge': pin_badge,
                    'tab_badge': tab_badge,
                    'aux': is_aux,
                    'aux_role': str(pn.get('aux_role') or '').strip(),
                    'live': is_live,
                    'attached': bool(linfo.get('attached')),
                    'clients': int(linfo.get('clients') or 0),
                    'is_current': bool(cur_sess and sess == cur_sess),
                    'is_active_tab': (tidx == active_tidx),
                    'is_active_pane': (pn.get('id') == active_pid),
                })

    # Include any remaining live unmanaged zmx sessions not listed in workspace manifests
    for sess in sorted(live.keys()):
        if sess in seen_sessions:
            continue
        seen_sessions.add(sess)
        linfo = live.get(sess) or {}
        pinfo = proc_info.get(sess) or {}
        pv = pvars_map.get(sess) or {}
        raw_cwd = str(pinfo.get('cwd') or linfo.get('cwd') or '').strip()
        fg_cmd = str(pinfo.get('cmd') or linfo.get('cmd') or '').strip()
        tab_title = str(pv.get('tab_name') or '').strip() or sess
        entries.append({
            'ws_id': '',
            'ws_name': 'unmanaged',
            'managed': False,
            'tab_idx': 0,
            'tab_num': 0,
            'pane_idx': 0,
            'pane_count': 1,
            'tab_title': tab_title,
            '_explicit_title': True,
            '_manifest_cmd': '',
            'session': sess,
            'cwd': raw_cwd,
            'short_cwd': _short_attach_cwd(raw_cwd),
            'fg_cmd': fg_cmd,
            'pin_icon': str(pv.get('pin_icon') or '').strip(),
            'pin_badge': str(pv.get('pin_badge') or '').strip(),
            'tab_badge': str(pv.get('tab_badge') or '').strip(),
            'aux': False,
            'aux_role': '',
            'live': True,
            'attached': bool(linfo.get('attached')),
            'clients': int(linfo.get('clients') or 0),
            'is_current': bool(cur_sess and sess == cur_sess),
            'is_active_tab': False,
            'is_active_pane': False,
        })

    # Detect shared monorepo leaf dirs (e.g. multiple `.../foo/src` or `.../bar/src`) so titles use distinguishing parent dirs
    leaf_parents: dict[str, set[str]] = {}
    for ent in entries:
        rc = str(ent.get('cwd') or '').strip().rstrip('/')
        if not rc or _is_generic_cwd(rc):
            continue
        leaf = os.path.basename(rc)
        parent = os.path.basename(os.path.dirname(rc).rstrip('/'))
        if leaf and parent:
            leaf_parents.setdefault(leaf, set()).add(parent)
    common_leaves = {lf for lf, parents in leaf_parents.items() if len(parents) >= 2}

    for ent in entries:
        if not ent.pop('_explicit_title', False):
            mcmd = str(ent.get('_manifest_cmd') or '')
            fg = str(ent.get('fg_cmd') or '')
            rc = str(ent.get('cwd') or '')
            non_shell_fg = fg if (fg and fg.lower() not in _SHELL_NAMES) else ''
            if ent.get('pin_icon') or _is_generic_cwd(rc):
                ent['tab_title'] = (
                    mcmd
                    or non_shell_fg
                    or _friendly_dir_name(rc, common_leaves=common_leaves)
                    or f"tab {ent.get('tab_num') or 1}"
                )
            else:
                ent['tab_title'] = (
                    _friendly_dir_name(rc, common_leaves=common_leaves)
                    or mcmd
                    or non_shell_fg
                    or f"tab {ent.get('tab_num') or 1}"
                )
        ent.pop('_manifest_cmd', None)

    return entries


def _fuzzy_subseq_score(token: str, text: str) -> int | None:
    """Return fuzzy subsequence score (higher is better) or None if `token` is not a subsequence of `text`."""
    if not token:
        return 0
    if not text:
        return None
    pos = text.find(token)
    if pos >= 0:
        bonus = 120 if pos == 0 else (90 if text[pos - 1] in ' /-_:.' else 60)
        return bonus - min(pos, 40)
    ti = 0
    tlen = len(token)
    score = 0
    prev_idx = -2
    for idx, ch in enumerate(text):
        if ch == token[ti]:
            if idx == 0 or text[idx - 1] in ' /-_:.' :
                score += 12
            elif idx == prev_idx + 1:
                score += 8
            else:
                score += 2
            prev_idx = idx
            ti += 1
            if ti == tlen:
                return max(1, score)
    return None


def _score_attach_entry(entry: dict[str, Any], query: str) -> int | None:
    """Score `entry` against multi-token space-separated `query`; returns None on mismatch."""
    q = (query or '').strip().lower()
    if not q:
        return 0
    tokens = q.split()
    sess = (entry.get('session') or '').lower()
    ws = (entry.get('ws_name') or '').lower()
    title = (entry.get('tab_title') or '').lower()
    fg = (entry.get('fg_cmd') or '').lower()
    cwd = (entry.get('cwd') or '').lower()
    dir_name = _friendly_dir_name(cwd).lower()
    tab_ref = f"{ws}[{entry.get('tab_num')}]" if entry.get('tab_num') else ws
    hay = ' '.join(p for p in (ws, tab_ref, title, fg, dir_name, cwd, sess, (entry.get('pin_icon') or '').lower()) if p)

    total = 0
    for tok in tokens:
        if tok == sess:
            total += 500
            continue
        if tok == title or tok == ws or tok == tab_ref:
            total += 320
            continue
        best: int | None = None
        for weight, field in (
            (3, title),
            (2, ws),
            (2, dir_name),
            (2, fg),
            (1, sess),
            (1, hay),
        ):
            sc = _fuzzy_subseq_score(tok, field)
            if sc is not None:
                cand = sc * weight
                if best is None or cand > best:
                    best = cand
        if best is None:
            return None
        total += best
    if entry.get('live'):
        total += 5
    return total


def _filter_attach_entries(entries: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    q = (query or '').strip()
    if not q:
        return list(entries)
    scored: list[tuple[int, int, dict[str, Any]]] = []
    for idx, ent in enumerate(entries):
        sc = _score_attach_entry(ent, q)
        if sc is not None:
            scored.append((sc, idx, ent))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [ent for _, _, ent in scored]


# --- Zero-dependency Catppuccin Mocha TUI for `kmux attach` ---

_A_RST = '\033[0m'
_A_BOLD = '\033[1m'
_A_DIM = '\033[2m'
_A_FG_CRUST = '\033[38;2;17;17;27m'
_A_FG_SUB = '\033[38;2;166;173;200m'
_A_FG_OVERLAY = '\033[38;2;108;112;134m'
_A_FG_SURF1 = '\033[38;2;69;71;90m'
_A_FG_TEXT = '\033[38;2;205;214;244m'
_A_FG_BLUE = '\033[38;2;137;180;250m'
_A_FG_MAUVE = '\033[38;2;203;166;247m'
_A_FG_GREEN = '\033[38;2;166;227;161m'
_A_FG_TEAL = '\033[38;2;148;226;213m'
_A_FG_PEACH = '\033[38;2;250;179;135m'
_A_FG_RED = '\033[38;2;243;139;168m'
_A_BG_SEL = '\033[48;2;49;50;68m'
_A_BG_MAUVE = '\033[48;2;203;166;247m'
_A_BG_PEACH = '\033[48;2;250;179;135m'
_A_BG_SURF1 = '\033[48;2;69;71;90m'
_A_CTRL_RE = re.compile(r'[\x00-\x08\x0b-\x1f\x7f]')
_A_ANSI_RE = re.compile(r'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])')


def _disp_width(text: str) -> int:
    w = 0
    for ch in text:
        cat = unicodedata.category(ch)
        if cat in ('Mn', 'Me', 'Cf'):
            continue
        eaw = unicodedata.east_asian_width(ch)
        w += 2 if eaw in ('W', 'F') else 1
    return w


def _clip_plain(text: str, max_w: int) -> str:
    if max_w <= 0:
        return ''
    if _disp_width(text) <= max_w:
        return text
    if max_w == 1:
        return '…'
    out: list[str] = []
    used = 0
    limit = max_w - 1
    for ch in text:
        cat = unicodedata.category(ch)
        cw = 0 if cat in ('Mn', 'Me', 'Cf') else (2 if unicodedata.east_asian_width(ch) in ('W', 'F') else 1)
        if used + cw > limit:
            break
        out.append(ch)
        used += cw
    return ''.join(out) + '…'


def _pad_plain(text: str, width: int) -> str:
    clipped = _clip_plain(text, width)
    rem = max(0, width - _disp_width(clipped))
    return clipped + (' ' * rem)


def _sanitize_preview_lines(raw_text: str) -> list[str]:
    clean = _A_ANSI_RE.sub('', raw_text or '').replace('\r\n', '\n').replace('\r', '\n')
    lines = [_A_CTRL_RE.sub('', ln.replace('\t', '  ')).rstrip() for ln in clean.split('\n')]
    while lines and not lines[-1]:
        lines.pop()
    return lines


class _AttachPreviewCache:
    """Async non-blocking cache of `zmx history --screen <session>` snapshots."""

    def __init__(self, on_ready: Any, ttl_seconds: float = 10.0) -> None:
        self._on_ready = on_ready
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, list[str]]] = {}
        self._inflight: set[str] = set()

    def clear(self, session: str | None = None) -> None:
        with self._lock:
            if session is None:
                self._cache.clear()
            else:
                self._cache.pop(session, None)

    def get(self, session: str) -> tuple[str, list[str]]:
        if not session:
            return ('empty', [])
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(session)
            if hit is not None and (now - hit[0]) < self._ttl:
                return ('ready', hit[1])
            loading = session in self._inflight
        return ('loading' if loading else 'miss', hit[1] if hit is not None else [])

    def request(self, session: str) -> None:
        if not session:
            return
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(session)
            if hit is not None and (now - hit[0]) < self._ttl:
                return
            if session in self._inflight:
                return
            self._inflight.add(session)

        def _worker() -> None:
            lines: list[str] = []
            try:
                zbin = _find_zmx()
                env = _zmx_env()
                res = subprocess.run(
                    [zbin, 'history', '--screen', session],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=1.5,
                    env=env,
                    check=False,
                )
                if res.returncode != 0:
                    res = subprocess.run(
                        [zbin, 'history', session],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=1.5,
                        env=env,
                        check=False,
                    )
                if res.returncode == 0:
                    lines = _sanitize_preview_lines(res.stdout or '')
            except Exception:
                lines = []
            finally:
                with self._lock:
                    self._inflight.discard(session)
                    self._cache[session] = (time.monotonic(), lines)
                with suppress(Exception):
                    self._on_ready()

        threading.Thread(target=_worker, name=f'kmux-ctl-prev-{session}', daemon=True).start()


def _decode_attach_bytes(buf: bytes) -> tuple[list[str], bytes]:
    """Decode raw terminal input bytes into logical events; returns `(events, leftover)`."""
    events: list[str] = []
    i = 0
    n = len(buf)
    while i < n:
        b = buf[i]
        if b == 0x1B:
            if i + 1 >= n:
                return (events, buf[i:])
            nxt = buf[i + 1]
            if nxt == ord('['):
                # CSI sequence (arrows, PgUp/PgDn, SGR mouse)
                j = i + 2
                while j < n and not (0x40 <= buf[j] <= 0x7E):
                    j += 1
                if j >= n:
                    return (events, buf[i:])
                seq = buf[i + 2 : j + 1].decode('ascii', errors='ignore')
                i = j + 1
                if seq.startswith('<') and seq[-1] in ('M', 'm'):
                    parts = seq[1:-1].split(';')
                    if len(parts) == 3 and all(p.isdigit() for p in parts):
                        btn, col, row = int(parts[0]), int(parts[1]), int(parts[2])
                        if seq[-1] == 'M':
                            if btn == 64:
                                events.append('WHEEL_UP')
                            elif btn == 65:
                                events.append('WHEEL_DOWN')
                            elif btn == 0:
                                events.append(f'MOUSE_CLICK:{col}:{row}')
                elif seq == 'A':
                    events.append('UP')
                elif seq == 'B':
                    events.append('DOWN')
                elif seq == 'H' or seq == '1~':
                    events.append('HOME')
                elif seq == 'F' or seq == '4~':
                    events.append('END')
                elif seq == '5~':
                    events.append('PGUP')
                elif seq == '6~':
                    events.append('PGDN')
                continue
            if nxt == ord('O'):
                if i + 2 >= n:
                    return (events, buf[i:])
                ch2 = chr(buf[i + 2])
                i += 3
                if ch2 == 'A':
                    events.append('UP')
                elif ch2 == 'B':
                    events.append('DOWN')
                elif ch2 == 'H':
                    events.append('HOME')
                elif ch2 == 'F':
                    events.append('END')
                continue
            events.append('ESC')
            i += 1
            continue
        if b in (0x0D, 0x0A):
            events.append('ENTER')
            i += 1
        elif b == 0x09:
            events.append('TAB')
            i += 1
        elif b in (0x7F, 0x08):
            events.append('BS')
            i += 1
        elif b == 0x03:
            events.append('CTRL_C')
            i += 1
        elif b == 0x04:
            events.append('CTRL_D')
            i += 1
        elif b == 0x01:
            events.append('CTRL_A')
            i += 1
        elif b == 0x0E:
            events.append('CTRL_N')
            i += 1
        elif b == 0x10:
            events.append('CTRL_P')
            i += 1
        elif b == 0x12:
            events.append('CTRL_R')
            i += 1
        elif b == 0x15:
            events.append('CTRL_U')
            i += 1
        elif b == 0x17:
            events.append('CTRL_W')
            i += 1
        elif b < 0x20:
            i += 1
        else:
            # UTF-8 character
            if b < 0x80:
                clen = 1
            elif (b & 0xE0) == 0xC0:
                clen = 2
            elif (b & 0xF0) == 0xE0:
                clen = 3
            elif (b & 0xF8) == 0xF0:
                clen = 4
            else:
                i += 1
                continue
            if i + clen > n:
                return (events, buf[i:])
            ch = buf[i : i + clen].decode('utf-8', errors='ignore')
            i += clen
            if ch and ch.isprintable():
                events.append(f'CHAR:{ch}')
    return (events, b'')


def _read_attach_key_events(
    fd: int,
    pending: bytes,
    *,
    wake_fd: int | None = None,
    timeout: float | None = None,
) -> tuple[list[str], bytes, bool]:
    """Read key/mouse events from raw `fd`, waking cleanly on `wake_fd`."""
    fds = [fd] + ([wake_fd] if wake_fd is not None else [])
    try:
        r, _, _ = select.select(fds, [], [], timeout)
    except (InterruptedError, OSError):
        return ([], pending, False)
    woke = bool(wake_fd is not None and wake_fd in r)
    if fd not in r:
        return ([], pending, woke)
    try:
        chunk = os.read(fd, 512)
    except OSError:
        return (['EOF'], b'', woke)
    if not chunk:
        return (['EOF'], b'', woke)
    buf = pending + chunk
    events, leftover = _decode_attach_bytes(buf)
    if leftover == b'\x1b':
        # Peek briefly for trailing escape sequence bytes; lone ESC otherwise.
        try:
            r2, _, _ = select.select([fd], [], [], 0.035)
        except (InterruptedError, OSError):
            r2 = []
        if r2:
            try:
                more = os.read(fd, 256)
            except OSError:
                more = b''
            if more:
                more_ev, leftover = _decode_attach_bytes(leftover + more)
                events.extend(more_ev)
        if leftover == b'\x1b':
            events.append('ESC')
            leftover = b''
    return (events, leftover, woke)


def _build_attach_display_rows(entries: list[dict[str, Any]], *, grouped: bool) -> list[dict[str, Any]]:
    """Build renderable rows (optional workspace headers + selectable entry rows)."""
    rows: list[dict[str, Any]] = []
    if not grouped:
        for idx, ent in enumerate(entries):
            rows.append({'kind': 'entry', 'entry_idx': idx, 'entry': ent})
        return rows
    last_ws: tuple[bool, str, str] | None = None
    for idx, ent in enumerate(entries):
        ws_key = (bool(ent.get('managed')), str(ent.get('ws_name') or ''), str(ent.get('ws_id') or ''))
        if ws_key != last_ws:
            last_ws = ws_key
            rows.append({
                'kind': 'header',
                'ws_name': str(ent.get('ws_name') or 'workspace'),
                'managed': bool(ent.get('managed')),
            })
        rows.append({'kind': 'entry', 'entry_idx': idx, 'entry': ent})
    return rows


def _format_attach_entry_row(
    entry: dict[str, Any],
    width: int,
    *,
    selected: bool,
    show_ws_prefix: bool,
) -> str:
    bg = _A_BG_SEL if selected else ''
    arrow = f'{_A_FG_PEACH}{_A_BOLD}▸{_A_RST}{bg}' if selected else f' {bg}'
    if entry.get('attached'):
        dot = f'{_A_FG_GREEN}●{_A_RST}{bg}'
    elif entry.get('live'):
        dot = f'{_A_FG_TEAL}○{_A_RST}{bg}'
    else:
        dot = f'{_A_FG_RED}✕{_A_RST}{bg}'

    ws_part = ''
    ws_w = 0
    if show_ws_prefix:
        wname = _clip_plain(str(entry.get('ws_name') or ''), 12)
        ws_col = _A_FG_MAUVE if entry.get('managed') else _A_FG_OVERLAY
        ws_part = f'{ws_col}{wname}{_A_RST}{bg} '
        ws_w = _disp_width(wname) + 1

    icon = str(entry.get('pin_icon') or '').strip()
    title = str(entry.get('tab_title') or entry.get('session') or '')
    if entry.get('pane_count', 1) > 1 and entry.get('managed'):
        title = f"{title}·{int(entry.get('pane_idx', 0)) + 1}"
    if entry.get('aux'):
        role = entry.get('aux_role') or 'aux'
        title = f'{title} [{role}]'
    if entry.get('is_current'):
        title = f'{title} (here)'

    fg_cmd = str(entry.get('fg_cmd') or '').strip()
    show_cmd = bool(fg_cmd and fg_cmd.lower() != title.lower())
    short_cwd = str(entry.get('short_cwd') or '').strip()

    # Fixed prefix width: ' ' + arrow(1) + ' ' + dot(1) + ' ' + ws_w = 5 + ws_w
    used = 5 + ws_w
    avail = max(4, width - used - 1)

    icon_str = ''
    if icon and avail > 4:
        icon_w = _disp_width(icon) + 1
        icon_str = f'{_A_FG_BLUE}{icon}{_A_RST}{bg} '
        avail = max(3, avail - icon_w)

    # Reserve space for right-aligned cwd and cmd when terminal is wide enough
    cwd_str = ''
    cwd_w = 0
    cmd_str = ''
    cmd_w = 0
    if short_cwd and avail >= 32:
        cwd_clip = _clip_plain(short_cwd, min(26, avail // 3))
        cwd_w = _disp_width(cwd_clip) + 2
        cwd_str = f'  {_A_FG_OVERLAY}{cwd_clip}{_A_RST}{bg}'
        avail -= cwd_w
    if show_cmd and avail >= 18:
        cmd_clip = _clip_plain(fg_cmd, min(14, avail // 3))
        cmd_w = _disp_width(cmd_clip) + 2
        cmd_str = f'  {_A_FG_BLUE}{cmd_clip}{_A_RST}{bg}'
        avail -= cmd_w

    title_clip = _clip_plain(title, avail)
    title_w = _disp_width(title_clip)
    title_style = f'{_A_FG_TEXT}{_A_BOLD}' if selected else (_A_FG_TEXT if entry.get('live') else _A_FG_OVERLAY)
    left_s = f' {arrow} {dot} {ws_part}{icon_str}{title_style}{title_clip}{_A_RST}{bg}{cmd_str}'
    left_w = used + (_disp_width(icon) + 1 if icon_str else 0) + title_w + cmd_w
    pad_mid = max(0, width - left_w - cwd_w - 1)
    return f'{bg}{left_s}{" " * pad_mid}{cwd_str} {_A_RST}'


def _render_attach_tui(
    entries: list[dict[str, Any]],
    *,
    total_count: int,
    query: str,
    sel_idx: int,
    scroll: int,
    cols: int,
    lines: int,
    preview_on: bool,
    include_all: bool,
    preview_status: str,
    preview_lines: list[str],
    toast: str = '',
) -> tuple[str, int, dict[int, int], dict[str, tuple[int, int, int]]]:
    """Render full-screen `kmux attach` TUI.

    Returns `(ansi_frame, new_scroll, row_to_entry_idx, footer_hitboxes)`.
    """
    cols = max(36, int(cols))
    lines = max(10, int(lines))
    inner_w = cols - 2
    sel_idx = max(0, min(sel_idx, len(entries) - 1)) if entries else 0
    grouped = not bool(query.strip())
    disp_rows = _build_attach_display_rows(entries, grouped=grouped)

    # Locate selected display row
    sel_disp_idx = 0
    for r_i, row in enumerate(disp_rows):
        if row['kind'] == 'entry' and row['entry_idx'] == sel_idx:
            sel_disp_idx = r_i
            break

    # Layout selection: side-by-side (>=100 cols), stacked (>=20 lines), or list-only
    body_h = max(3, lines - 5)  # top border, search, divider, footer, bottom border
    layout = 'list'
    if preview_on:
        if cols >= 100:
            layout = 'side'
        elif lines >= 20:
            layout = 'bottom'

    if layout == 'side':
        list_w = max(36, int(inner_w * 0.54))
        prev_w = max(20, inner_w - list_w - 1)
        list_h = body_h
        prev_h = body_h
    elif layout == 'bottom':
        list_w = inner_w
        prev_w = inner_w
        list_h = max(4, int(body_h * 0.56))
        prev_h = max(3, body_h - list_h - 1)
    else:
        list_w = inner_w
        prev_w = 0
        list_h = body_h
        prev_h = 0

    # Keep selected row (and its preceding group header when jumping to top of group) in view
    max_scroll = max(0, len(disp_rows) - list_h)
    new_scroll = max(0, min(scroll, max_scroll))
    if sel_disp_idx < new_scroll:
        new_scroll = sel_disp_idx
        if new_scroll > 0 and disp_rows[new_scroll - 1]['kind'] == 'header':
            new_scroll -= 1
    elif sel_disp_idx >= new_scroll + list_h:
        new_scroll = sel_disp_idx - list_h + 1
    new_scroll = max(0, min(new_scroll, max_scroll))

    # --- Top border ---
    title_raw = ' kmux attach '
    title_badge = f'{_A_BG_MAUVE}{_A_FG_CRUST}{_A_BOLD}{title_raw}{_A_RST}'
    title_w = len(title_raw)
    cnt_txt = f' {len(entries)}/{total_count} ' if query.strip() else f' {len(entries)} live '
    all_badge = f' {_A_BG_PEACH}{_A_FG_CRUST}{_A_BOLD} ALL {_A_RST}' if include_all else ''
    all_w = 6 if include_all else 0
    right_hint = ' Ctrl+\\ detach ' if cols >= 54 else ''
    right_w = len(right_hint)
    fill_w = max(0, inner_w - title_w - len(cnt_txt) - all_w - right_w - 1)
    top_line = (
        f'{_A_FG_SURF1}╭─{_A_RST}{title_badge}'
        f'{_A_FG_SUB}{cnt_txt}{_A_RST}{all_badge}'
        f'{_A_FG_SURF1}{"─" * fill_w}{_A_RST}'
        f'{_A_FG_OVERLAY}{right_hint}{_A_RST}'
        f'{_A_FG_SURF1}╮{_A_RST}'
    )

    # --- Search bar (row 2, 1-based) ---
    if query:
        q_clip = _clip_plain(query, max(4, inner_w - 8))
        q_render = f'{_A_FG_TEXT}{_A_BOLD}{q_clip}{_A_RST}{_A_FG_PEACH}█{_A_RST}'
        q_w = _disp_width(q_clip) + 1
    else:
        ph = _clip_plain('type to filter workspace, tab, cwd, cmd…', max(4, inner_w - 8))
        q_render = f'{_A_FG_OVERLAY}{ph}{_A_RST}'
        q_w = _disp_width(ph)
    s_pad = max(0, inner_w - 4 - q_w)
    search_line = (
        f'{_A_FG_SURF1}│{_A_RST} '
        f'{_A_FG_MAUVE}{_A_BOLD}>{_A_RST}  {q_render}{" " * s_pad}'
        f'{_A_FG_SURF1}│{_A_RST}'
    )

    # --- Divider (row 3) ---
    if layout == 'side':
        div_line = f'{_A_FG_SURF1}├{"─" * list_w}┬{"─" * prev_w}┤{_A_RST}'
    else:
        div_line = f'{_A_FG_SURF1}├{"─" * inner_w}┤{_A_RST}'

    # --- Build list pane lines ---
    row_to_entry_idx: dict[int, int] = {}
    list_lines: list[str] = []
    if not entries:
        msg = f'No sessions matching "{query}"' if query.strip() else 'No live zmx sessions found (press Ctrl+A for all)'
        msg_c = _clip_plain(msg, max(4, list_w - 4))
        pad_l = max(0, (list_w - _disp_width(msg_c)) // 2)
        pad_r = max(0, list_w - pad_l - _disp_width(msg_c))
        for r in range(list_h):
            if r == list_h // 2:
                list_lines.append(f'{" " * pad_l}{_A_FG_OVERLAY}{msg_c}{_A_RST}{" " * pad_r}')
            else:
                list_lines.append(' ' * list_w)
    else:
        slice_rows = disp_rows[new_scroll : new_scroll + list_h]
        for r_off in range(list_h):
            screen_row = 4 + r_off  # 1-based terminal row
            if r_off < len(slice_rows):
                row = slice_rows[r_off]
                if row['kind'] == 'header':
                    wlabel = str(row['ws_name'])
                    h_col = _A_FG_MAUVE if row['managed'] else _A_FG_OVERLAY
                    hdr_txt = _clip_plain(f' {wlabel} ', max(4, list_w - 4))
                    rule_n = max(0, list_w - 2 - _disp_width(hdr_txt))
                    list_lines.append(
                        f'{_A_FG_SURF1} ─{_A_RST}{h_col}{_A_BOLD}{hdr_txt}{_A_RST}{_A_FG_SURF1}{"─" * rule_n}{_A_RST}'
                    )
                else:
                    eidx = int(row['entry_idx'])
                    row_to_entry_idx[screen_row] = eidx
                    list_lines.append(
                        _format_attach_entry_row(
                            row['entry'],
                            list_w,
                            selected=(eidx == sel_idx),
                            show_ws_prefix=(not grouped),
                        )
                    )
            else:
                list_lines.append(' ' * list_w)

    # --- Build preview pane lines ---
    prev_out: list[str] = []
    if layout in ('side', 'bottom'):
        sel_ent = entries[sel_idx] if entries else None
        if sel_ent is None:
            prev_out = [' ' * prev_w for _ in range(prev_h)]
        else:
            hdr_raw = f" {sel_ent['ws_name']} · {sel_ent['tab_title']} ({sel_ent['session']})"
            hdr_c = _pad_plain(hdr_raw, prev_w)
            prev_out.append(f'{_A_BG_SURF1}{_A_FG_SUB}{_A_BOLD}{hdr_c}{_A_RST}')
            content_h = max(0, prev_h - 1)
            if not sel_ent.get('live'):
                body_p = [' (session stopped — Enter will start a new shell)']
            elif preview_status in ('loading', 'miss'):
                body_p = [' Loading screen preview…']
            elif not preview_lines:
                body_p = [' (empty screen)']
            else:
                body_p = preview_lines[-content_h:] if content_h > 0 else []
            for p_i in range(content_h):
                raw_ln = body_p[p_i] if p_i < len(body_p) else ''
                padded = _pad_plain(' ' + raw_ln if raw_ln and not raw_ln.startswith(' ') else raw_ln, prev_w)
                color = _A_FG_OVERLAY if (not sel_ent.get('live') or preview_status in ('loading', 'miss') or not preview_lines) else _A_FG_SUB
                prev_out.append(f'{color}{padded}{_A_RST}')

    # --- Assemble body ---
    body_lines: list[str] = []
    if layout == 'side':
        for r in range(body_h):
            body_lines.append(
                f'{_A_FG_SURF1}│{_A_RST}{list_lines[r]}{_A_FG_SURF1}│{_A_RST}{prev_out[r]}{_A_FG_SURF1}│{_A_RST}'
            )
    elif layout == 'bottom':
        for r in range(list_h):
            body_lines.append(f'{_A_FG_SURF1}│{_A_RST}{list_lines[r]}{_A_FG_SURF1}│{_A_RST}')
        body_lines.append(f'{_A_FG_SURF1}├{"─" * inner_w}┤{_A_RST}')
        for r in range(prev_h):
            body_lines.append(f'{_A_FG_SURF1}│{_A_RST}{prev_out[r]}{_A_FG_SURF1}│{_A_RST}')
    else:
        for r in range(list_h):
            body_lines.append(f'{_A_FG_SURF1}│{_A_RST}{list_lines[r]}{_A_FG_SURF1}│{_A_RST}')

    # --- Footer & hitboxes (1-based row = lines - 1) ---
    footer_row = lines - 1
    footer_hitboxes: dict[str, tuple[int, int, int]] = {}
    if toast:
        t_c = _pad_plain(f' {toast}', inner_w)
        foot_line = f'{_A_FG_SURF1}│{_A_RST}{_A_FG_PEACH}{t_c}{_A_RST}{_A_FG_SURF1}│{_A_RST}'
    else:
        items: list[tuple[str, str, str]] = [
            ('attach', 'Enter', 'attach'),
            ('preview', 'Tab', 'hide prev' if preview_on else 'preview'),
            ('all', '^A', 'live only' if include_all else 'all'),
            ('refresh', '^R', 'refresh'),
            ('quit', 'Esc', 'quit'),
        ]
        parts_f: list[str] = [' ']
        cur_col = 3  # 1-based col inside left border + leading space
        for idx_i, (act_id, key_lbl, desc_lbl) in enumerate(items):
            sep = '  ' if idx_i > 0 else ''
            tok_w = len(sep) + len(key_lbl) + 1 + len(desc_lbl)
            if cur_col - 2 + tok_w > inner_w:
                break
            if sep:
                parts_f.append(sep)
                cur_col += len(sep)
            start_c = cur_col
            parts_f.append(f'{_A_FG_MAUVE}{_A_BOLD}{key_lbl}{_A_RST} {_A_FG_SUB}{desc_lbl}{_A_RST}')
            end_c = start_c + len(key_lbl) + 1 + len(desc_lbl) - 1
            footer_hitboxes[act_id] = (footer_row, start_c, end_c)
            cur_col = end_c + 1
        rem_f = max(0, inner_w - (cur_col - 2))
        foot_line = f'{_A_FG_SURF1}│{_A_RST}{"".join(parts_f)}{" " * rem_f}{_A_FG_SURF1}│{_A_RST}'

    # --- Bottom border ---
    if layout == 'side':
        bot_line = f'{_A_FG_SURF1}╰{"─" * list_w}┴{"─" * prev_w}╯{_A_RST}'
    else:
        bot_line = f'{_A_FG_SURF1}╰{"─" * inner_w}╯{_A_RST}'

    frame = '\033[?2026h\033[H' + '\r\n'.join([top_line, search_line, div_line, *body_lines, foot_line, bot_line]) + '\033[?2026l'
    return (frame, new_scroll, row_to_entry_idx, footer_hitboxes)


def _exec_zmx_attach(entry: dict[str, Any]) -> int:
    """Attach interactively to `entry['session']` via `zmx attach` with `Ctrl+\\` detach enabled."""
    sess = str(entry.get('session') or '').strip()
    if not sess:
        return 1
    env = dict(os.environ)
    env.pop('ZMX_NO_DETACH_KEY', None)
    if sys.platform.startswith('linux'):
        env.setdefault('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')
    run_cwd: str | None = None
    if not entry.get('live'):
        cand_cwd = str(entry.get('cwd') or '').strip()
        if cand_cwd and os.path.isdir(cand_cwd):
            run_cwd = cand_cwd
    ws_name = str(entry.get('ws_name') or '').strip()
    title = str(entry.get('tab_title') or sess).strip()
    banner = f'[kmux] attaching to {ws_name} · {title} ({sess}) — press Ctrl+\\ to detach\n'
    with suppress(OSError):
        sys.stderr.write(banner)
        sys.stderr.flush()
    res = subprocess.run([_find_zmx(), 'attach', sess], env=env, cwd=run_cwd, check=False)
    return int(res.returncode)


def _run_attach_picker(
    entries: list[dict[str, Any]],
    *,
    initial_query: str = '',
    select_session: str = '',
    include_all: bool = False,
    no_preview: bool = False,
    preview_cache: _AttachPreviewCache | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """Run the interactive attach TUI; returns `(selected_entry_or_None, include_all_state)`."""
    fd = sys.stdin.fileno()
    out_fd = sys.stdout.fileno()
    orig_term = termios.tcgetattr(fd)
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)

    def _wake() -> None:
        with suppress(OSError):
            os.write(wake_w, b'x')

    def _drain_wake() -> None:
        with suppress(OSError):
            while os.read(wake_r, 1024):
                pass

    cache = preview_cache if preview_cache is not None else _AttachPreviewCache(_wake)
    cache._on_ready = _wake

    prev_winch = None
    with suppress(Exception):
        prev_winch = signal.signal(signal.SIGWINCH, lambda _s, _f: _wake())

    query = initial_query
    cur_all = bool(include_all)
    all_entries = list(entries)
    filtered = _filter_attach_entries(all_entries, query)
    sel_idx = 0
    if select_session:
        for i, ent in enumerate(filtered):
            if ent.get('session') == select_session:
                sel_idx = i
                break
    scroll = 0
    try:
        sz0 = os.get_terminal_size(out_fd)
        cols0, lines0 = sz0.columns, sz0.lines
    except OSError:
        cols0, lines0 = 80, 24
    preview_on = (not no_preview) and (cols0 >= 90 or lines0 >= 24)
    toast = ''
    toast_until = 0.0
    pending_bytes = b''
    row_to_entry_idx: dict[int, int] = {}
    footer_hitboxes: dict[str, tuple[int, int, int]] = {}
    chosen: dict[str, Any] | None = None

    try:
        tty.setraw(fd)
        with suppress(OSError):
            os.write(out_fd, b'\033[?1049h\033[?25l\033[?1000h\033[?1006h')
        need_render = True
        while True:
            if toast and time.monotonic() >= toast_until:
                toast = ''
                need_render = True
            if need_render:
                try:
                    sz = os.get_terminal_size(out_fd)
                    cols, lines = sz.columns, sz.lines
                except OSError:
                    cols, lines = 80, 24
                sel_ent = filtered[sel_idx] if (0 <= sel_idx < len(filtered)) else None
                prev_status, prev_lines = ('empty', [])
                if preview_on and sel_ent is not None and sel_ent.get('live'):
                    sess_p = str(sel_ent.get('session') or '')
                    prev_status, prev_lines = cache.get(sess_p)
                    if prev_status == 'miss':
                        cache.request(sess_p)
                        prev_status = 'loading'
                frame, scroll, row_to_entry_idx, footer_hitboxes = _render_attach_tui(
                    filtered,
                    total_count=len(all_entries),
                    query=query,
                    sel_idx=sel_idx,
                    scroll=scroll,
                    cols=cols,
                    lines=lines,
                    preview_on=preview_on,
                    include_all=cur_all,
                    preview_status=prev_status,
                    preview_lines=prev_lines,
                    toast=toast,
                )
                with suppress(OSError):
                    os.write(out_fd, frame.encode('utf-8'))
                need_render = False

            read_to = 0.4 if toast else None
            events, pending_bytes, woke = _read_attach_key_events(
                fd, pending_bytes, wake_fd=wake_r, timeout=read_to
            )
            if woke:
                _drain_wake()
                need_render = True
            for ev in events:
                if ev in ('EOF', 'CTRL_C'):
                    return (None, cur_all)
                if ev == 'CTRL_D':
                    if not query:
                        return (None, cur_all)
                    query = ''
                    filtered = _filter_attach_entries(all_entries, query)
                    sel_idx = 0
                    scroll = 0
                    need_render = True
                elif ev == 'ESC':
                    if query:
                        query = ''
                        filtered = _filter_attach_entries(all_entries, query)
                        sel_idx = 0
                        scroll = 0
                        need_render = True
                    else:
                        return (None, cur_all)
                elif ev == 'ENTER':
                    if 0 <= sel_idx < len(filtered):
                        chosen = filtered[sel_idx]
                        return (chosen, cur_all)
                elif ev in ('UP', 'CTRL_P', 'WHEEL_UP'):
                    if filtered:
                        sel_idx = (sel_idx - 1) % len(filtered) if ev != 'WHEEL_UP' else max(0, sel_idx - 1)
                        need_render = True
                elif ev in ('DOWN', 'CTRL_N', 'WHEEL_DOWN'):
                    if filtered:
                        sel_idx = (sel_idx + 1) % len(filtered) if ev != 'WHEEL_DOWN' else min(len(filtered) - 1, sel_idx + 1)
                        need_render = True
                elif ev == 'PGUP':
                    if filtered:
                        sel_idx = max(0, sel_idx - 8)
                        need_render = True
                elif ev == 'PGDN':
                    if filtered:
                        sel_idx = min(len(filtered) - 1, sel_idx + 8)
                        need_render = True
                elif ev == 'HOME':
                    sel_idx = 0
                    need_render = True
                elif ev == 'END':
                    sel_idx = max(0, len(filtered) - 1)
                    need_render = True
                elif ev == 'TAB':
                    preview_on = not preview_on
                    need_render = True
                elif ev == 'CTRL_A':
                    cur_all = not cur_all
                    cur_sel_sess = filtered[sel_idx]['session'] if (0 <= sel_idx < len(filtered)) else ''
                    all_entries = _collect_attach_entries(include_all=cur_all)
                    filtered = _filter_attach_entries(all_entries, query)
                    sel_idx = next((i for i, e in enumerate(filtered) if e.get('session') == cur_sel_sess), 0)
                    scroll = 0
                    toast = 'Showing all panes (including aux/stopped)' if cur_all else 'Showing live panes only'
                    toast_until = time.monotonic() + 1.5
                    need_render = True
                elif ev == 'CTRL_R':
                    cur_sel_sess = filtered[sel_idx]['session'] if (0 <= sel_idx < len(filtered)) else ''
                    cache.clear()
                    all_entries = _collect_attach_entries(include_all=cur_all)
                    filtered = _filter_attach_entries(all_entries, query)
                    sel_idx = next((i for i, e in enumerate(filtered) if e.get('session') == cur_sel_sess), 0)
                    toast = 'Refreshed'
                    toast_until = time.monotonic() + 1.2
                    need_render = True
                elif ev == 'BS':
                    if query:
                        query = query[:-1]
                        filtered = _filter_attach_entries(all_entries, query)
                        sel_idx = 0
                        scroll = 0
                        need_render = True
                elif ev == 'CTRL_U':
                    if query:
                        query = ''
                        filtered = _filter_attach_entries(all_entries, query)
                        sel_idx = 0
                        scroll = 0
                        need_render = True
                elif ev == 'CTRL_W':
                    if query:
                        query = re.sub(r'\S+\s*$', '', query)
                        filtered = _filter_attach_entries(all_entries, query)
                        sel_idx = 0
                        scroll = 0
                        need_render = True
                elif ev.startswith('CHAR:'):
                    query += ev[5:]
                    filtered = _filter_attach_entries(all_entries, query)
                    sel_idx = 0
                    scroll = 0
                    need_render = True
                elif ev.startswith('MOUSE_CLICK:'):
                    parts_m = ev.split(':')
                    if len(parts_m) == 3 and parts_m[1].isdigit() and parts_m[2].isdigit():
                        mcol, mrow = int(parts_m[1]), int(parts_m[2])
                        if mrow in row_to_entry_idx:
                            clicked_idx = row_to_entry_idx[mrow]
                            if clicked_idx == sel_idx and 0 <= clicked_idx < len(filtered):
                                return (filtered[clicked_idx], cur_all)
                            sel_idx = clicked_idx
                            need_render = True
                        else:
                            for act_id, (frow, fc0, fc1) in footer_hitboxes.items():
                                if mrow == frow and fc0 <= mcol <= fc1:
                                    if act_id == 'attach' and 0 <= sel_idx < len(filtered):
                                        return (filtered[sel_idx], cur_all)
                                    if act_id == 'preview':
                                        preview_on = not preview_on
                                        need_render = True
                                    elif act_id == 'all':
                                        cur_all = not cur_all
                                        all_entries = _collect_attach_entries(include_all=cur_all)
                                        filtered = _filter_attach_entries(all_entries, query)
                                        sel_idx = 0
                                        scroll = 0
                                        need_render = True
                                    elif act_id == 'refresh':
                                        cache.clear()
                                        all_entries = _collect_attach_entries(include_all=cur_all)
                                        filtered = _filter_attach_entries(all_entries, query)
                                        sel_idx = 0
                                        need_render = True
                                    elif act_id == 'quit':
                                        return (None, cur_all)
                                    break
    finally:
        with suppress(OSError):
            os.write(out_fd, b'\033[?1006l\033[?1000l\033[?25h\033[?1049l')
        with suppress(Exception):
            termios.tcsetattr(fd, termios.TCSADRAIN, orig_term)
        if prev_winch is not None:
            with suppress(Exception):
                signal.signal(signal.SIGWINCH, prev_winch)
        for pfd in (wake_r, wake_w):
            with suppress(OSError):
                os.close(pfd)


def cmd_attach(args: argparse.Namespace) -> int:
    include_all = bool(getattr(args, 'all', False))
    once = bool(getattr(args, 'once', False))
    no_preview = bool(getattr(args, 'no_preview', False))
    query = ' '.join(getattr(args, 'query', []) or []).strip()

    entries = _collect_attach_entries(include_all=include_all)
    is_tty = bool(sys.stdin.isatty() and sys.stdout.isatty())
    last_sess = ''
    initial_q = ''

    # Direct query resolution: exact session match or unique fuzzy match attaches immediately
    if query:
        exact = next((e for e in entries if e.get('session') == query), None)
        if exact is None:
            q_low = query.lower()
            exact = next((e for e in entries if str(e.get('session') or '').lower() == q_low), None)
        chosen_direct: dict[str, Any] | None = exact
        if chosen_direct is None:
            matches = _filter_attach_entries(entries, query)
            if len(matches) == 1:
                chosen_direct = matches[0]
            elif not is_tty:
                if not matches:
                    sys.stderr.write(f'kmux attach: no session matching {query!r}\n')
                else:
                    sys.stderr.write(f'kmux attach: ambiguous query {query!r} ({len(matches)} matches):\n')
                    for m in matches[:10]:
                        sys.stderr.write(f"  {m['ws_name']} · {m['tab_title']}  ({m['session']})\n")
                return 1
            else:
                initial_q = query

        if chosen_direct is not None:
            rc = _exec_zmx_attach(chosen_direct)
            if once or not is_tty:
                return rc
            last_sess = str(chosen_direct.get('session') or '')
            entries = _collect_attach_entries(include_all=include_all)

    if not is_tty:
        sys.stderr.write('kmux attach: interactive picker requires a TTY (pass a session query or use `kmux ls --all`)\n')
        return 1

    preview_cache = _AttachPreviewCache(lambda: None)
    while True:
        chosen, include_all = _run_attach_picker(
            entries,
            initial_query=initial_q,
            select_session=last_sess,
            include_all=include_all,
            no_preview=no_preview,
            preview_cache=preview_cache,
        )
        initial_q = ''
        if chosen is None:
            return 0
        last_sess = str(chosen.get('session') or '')
        rc = _exec_zmx_attach(chosen)
        if once:
            return rc
        preview_cache.clear(last_sess)
        entries = _collect_attach_entries(include_all=include_all)


def _parse_env_pairs(pairs: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in pairs or []:
        if '=' in item:
            k, v = item.split('=', 1)
            if k.strip():
                out[k.strip()] = v
    return out


def _print_rpc_result(res: dict[str, Any], as_json: bool) -> int:
    if as_json:
        print(json.dumps(res))
    elif not res.get('ok'):
        sys.stderr.write(f"kmux: {res.get('error', 'unknown error')}\n")
    if not res.get('ok'):
        return 1
    if 'waited' in res:
        if not res.get('waited'):
            return 1
        code = res.get('exit_code')
        if isinstance(code, int) and not isinstance(code, bool):
            return code
    return 0


def cmd_hosts(args: argparse.Namespace) -> int:
    res = _rpc_call({'op': 'hosts'}, timeout=10.0)
    if not res.get('ok'):
        return _print_rpc_result(res, args.json)
    if args.json:
        print(json.dumps(res, indent=2))
        return 0
    rows = res.get('hosts') or []
    if not rows:
        print('No reachable hosts.')
        return 0
    for r in rows:
        mark = '*' if r.get('is_current') else ' '
        alias = str(r.get('alias') or r.get('host') or '-')
        host = str(r.get('host') or '-')
        wins = int(r.get('windows') or 0)
        st = 'online' if r.get('connected') else 'offline'
        ops = r.get('allowed_ops') or []
        ops_str = ','.join(str(x) for x in ops) if isinstance(ops, list) else ''
        print(f"{mark} {alias:<14}  {host:<28}  {st:<7} ({wins}w)  {ops_str}")
    return 0


def cmd_ping(args: argparse.Namespace) -> int:
    target_host = _target_host_from_args(args)
    res = _rpc_call(_with_target_host({'op': 'ping'}, target_host), timeout=5.0)
    if args.json:
        print(json.dumps(res))
    elif res.get('ok'):
        print(f"ok host={res.get('host')} kitty_pid={res.get('kitty_pid')} windows={res.get('windows')}")
    else:
        sys.stderr.write(f"kmux: {res.get('error')}\n")
    return 0 if res.get('ok') else 1


def _rpc_open_stream(
    req: dict[str, Any],
    timeout: float = 20.0,
    sock_path: str = '',
    *,
    max_response_bytes: int = _DEFAULT_RPC_MAX_RESPONSE_BYTES,
) -> tuple[socket.socket | None, dict[str, Any], bytes]:
    """Open a ctl Unix socket, send `req`, read the first JSON response line, and keep socket open.

    Returns `(sock, first_response, leftover_bytes)`. On error `sock` is `None`.
    """
    paths_list = [sock_path] if sock_path else _candidate_ctl_socks()
    if not paths_list:
        return (None, {'ok': False, 'error': f'kmux-ctl socket not found ({_default_ctl_sock()})'}, b'')
    payload = dict(req)
    pane_tok = (os.environ.get('KMUX_PANE_TOKEN') or '').strip()
    if pane_tok and 'caller_token' not in payload:
        payload['caller_token'] = pane_tok
    if 'caller_session' not in payload:
        cur_sess = (
            os.environ.get('ZMX_SESSION')
            or os.environ.get('KMUX_SESSION')
            or os.environ.get('SHPOOL_SESSION')
            or ''
        ).strip()
        if cur_sess:
            payload['caller_session'] = cur_sess
    if 'caller_ws_id' not in payload:
        cur_ws = (os.environ.get('KMUX_WS_ID') or '').strip()
        if cur_ws:
            payload['caller_ws_id'] = cur_ws
    raw = (json.dumps(payload, separators=(',', ':')) + '\n').encode('utf-8')
    seen_real: set[str] = set()
    last_err = 'no reachable kmux-ctl socket'
    for path in paths_list:
        if not os.path.exists(path):
            continue
        rp = os.path.realpath(path)
        if rp in seen_real:
            continue
        seen_real.add(rp)
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(timeout)
            try:
                s.connect(path)
            except OSError as err:
                last_err = f'{path}: {err}'
                with suppress(OSError):
                    s.close()
                continue
            s.sendall(raw)
            buf = bytearray()
            while len(buf) < max_response_bytes:
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf.extend(chunk)
                if b'\n' in chunk:
                    break
            if b'\n' in buf:
                nl = buf.index(b'\n')
                line = bytes(buf[:nl]).decode('utf-8', errors='replace').strip()
                rest = bytes(buf[nl + 1 :])
            else:
                line = bytes(buf).decode('utf-8', errors='replace').strip()
                rest = b''
            if not line:
                with suppress(OSError):
                    s.close()
                return (None, {'ok': False, 'error': 'empty response from Kitty'}, b'')
            data = json.loads(line)
            resp = data if isinstance(data, dict) else {'ok': True, 'result': data}
            if not resp.get('ok'):
                with suppress(OSError):
                    s.close()
                return (None, resp, b'')
            return (s, resp, rest)
        except Exception as err:
            with suppress(OSError):
                s.close()
            return (None, {'ok': False, 'error': f'{path}: {err}'}, b'')
    return (None, {'ok': False, 'error': last_err}, b'')


def _format_tunnel_duration(secs: Any) -> str:
    try:
        s = max(0, int(secs or 0))
    except (TypeError, ValueError):
        return '0s'
    if s < 60:
        return f'{s}s'
    mins, rem_s = divmod(s, 60)
    hours, rem_m = divmod(mins, 60)
    if hours > 0:
        return f'{hours}h{rem_m}m' if rem_m else f'{hours}h'
    return f'{rem_m}m' if rem_s < 30 or rem_m >= 5 else f'{rem_m}m{rem_s}s'


def _format_tunnel_mapping(tun: dict[str, Any]) -> str:
    host = str(tun.get('host') or '')
    lport = int(tun.get('local_port') or 0)
    rport = int(tun.get('remote_port') or 0)
    if str(tun.get('direction') or '') == 'to_local':
        return f'{host}:{rport} -> http://localhost:{lport}'
    return f'localhost:{lport} -> {host}:{rport}'


def cmd_tunnel_open(args: argparse.Namespace) -> int:
    if args.to_local is not None:
        if args.remote_port is not None:
            sys.stderr.write('kmux: --remote-port cannot be used with --to-local (pass the remote port to --to-local)\n')
            return 2
        direction = 'to_local'
        target_port = int(args.to_local)
        bind_port = args.local_port
    elif args.to_remote is not None:
        if args.local_port is not None:
            sys.stderr.write('kmux: --local-port cannot be used with --to-remote (pass the local port to --to-remote)\n')
            return 2
        direction = 'to_remote'
        target_port = int(args.to_remote)
        bind_port = args.remote_port
    else:
        sys.stderr.write('kmux: specify --to-local <port> or --to-remote <port>\n')
        return 2

    target_host = _target_host_from_args(args)
    req: dict[str, Any] = _with_target_host({
        'op': 'tunnel_open',
        'direction': direction,
        'target_port': target_port,
        'bind_port': bind_port,
        'ttl': args.ttl or '',
        'label': args.label or '',
        'wait': bool(args.wait),
    }, target_host)

    if not args.wait:
        res = _rpc_call(req, timeout=20.0)
        if args.json:
            print(json.dumps(res))
        elif res.get('ok'):
            tun = res.get('tunnel') or {}
            tid = tun.get('id', '')
            rem = _format_tunnel_duration(tun.get('remaining_secs', tun.get('ttl_secs')))
            lbl = str(tun.get('label') or '').strip()
            lbl_s = f' [{lbl}]' if lbl else ''
            print(f'Opened tunnel {tid}: {_format_tunnel_mapping(tun)} (ttl {rem}){lbl_s}')
        else:
            sys.stderr.write(f"kmux: {res.get('error')}\n")
        return 0 if res.get('ok') else 1

    sock, res, rest = _rpc_open_stream(req, timeout=20.0)
    if sock is None or not res.get('ok'):
        if sock is not None:
            with suppress(OSError):
                sock.close()
        if args.json:
            print(json.dumps(res))
        else:
            sys.stderr.write(f"kmux: {res.get('error')}\n")
        return 1

    tun = res.get('tunnel') or {}
    tid = str(tun.get('id') or '')
    if args.json:
        print(json.dumps(res), flush=True)
    else:
        rem = _format_tunnel_duration(tun.get('remaining_secs', tun.get('ttl_secs')))
        lbl = str(tun.get('label') or '').strip()
        lbl_s = f' [{lbl}]' if lbl else ''
        print(f'Opened tunnel {tid}: {_format_tunnel_mapping(tun)} (ttl {rem}){lbl_s}', flush=True)

    stop_requested = [False]
    prev_int = None
    prev_term = None
    is_main_thread = threading.current_thread() is threading.main_thread()

    def _on_sig(_signum: int, _frame: Any) -> None:
        stop_requested[0] = True

    if is_main_thread:
        with suppress(ValueError, OSError):
            prev_int = signal.signal(signal.SIGINT, _on_sig)
        with suppress(ValueError, OSError):
            prev_term = signal.signal(signal.SIGTERM, _on_sig)

    event_msg: dict[str, Any] | None = None
    buf = bytearray(rest)
    try:
        sock.settimeout(0.5)
        while not stop_requested[0]:
            if b'\n' in buf:
                nl = buf.index(b'\n')
                line = bytes(buf[:nl]).decode('utf-8', errors='replace').strip()
                del buf[: nl + 1]
                if line:
                    with suppress(Exception):
                        parsed = json.loads(line)
                        if isinstance(parsed, dict):
                            event_msg = parsed
                    break
            try:
                rlist, _, _ = select.select([sock], [], [], 0.25)
            except (InterruptedError, OSError, ValueError):
                if stop_requested[0]:
                    break
                continue
            if rlist:
                try:
                    chunk = sock.recv(4096)
                except OSError:
                    break
                if not chunk:
                    break
                buf.extend(chunk)
    except KeyboardInterrupt:
        stop_requested[0] = True
    finally:
        with suppress(OSError):
            sock.close()
        if is_main_thread:
            if prev_int is not None:
                with suppress(ValueError, OSError):
                    signal.signal(signal.SIGINT, prev_int)
            if prev_term is not None:
                with suppress(ValueError, OSError):
                    signal.signal(signal.SIGTERM, prev_term)

    if stop_requested[0] and tid:
        with suppress(Exception):
            _rpc_call(_with_target_host({'op': 'tunnel_close', 'id': tid}, target_host), timeout=3.0)
        if not args.json:
            sys.stderr.write(f'Closed tunnel {tid}.\n')
        return 0

    ev = str((event_msg or {}).get('event') or 'closed')
    if args.json and event_msg is not None:
        print(json.dumps(event_msg), flush=True)
    elif not args.json:
        if ev == 'dropped':
            err = str(((event_msg or {}).get('tunnel') or {}).get('err') or '').strip()
            detail = f' ({err})' if err else ''
            sys.stderr.write(f'Tunnel {tid} dropped{detail}.\n')
        else:
            sys.stderr.write(f'Tunnel {tid} closed.\n')
    return 1 if ev == 'dropped' else 0


def cmd_tunnel_ls(args: argparse.Namespace) -> int:
    target_host = _target_host_from_args(args)
    res = _rpc_call(_with_target_host({'op': 'tunnel_ls'}, target_host), timeout=8.0)
    if args.json:
        print(json.dumps(res))
        return 0 if res.get('ok') else 1
    if not res.get('ok'):
        sys.stderr.write(f"kmux: {res.get('error')}\n")
        return 1
    tunnels = res.get('tunnels') or []
    if not tunnels:
        print('No active tunnels.')
        return 0
    print(f"{'ID':<10} {'DIR':<9} {'STATUS':<8} {'TTL':<7} {'MAPPING':<42} {'LABEL'}")
    for tun in tunnels:
        tid = str(tun.get('id') or '')
        direction = 'to-local' if tun.get('direction') == 'to_local' else 'to-remote'
        status = str(tun.get('status') or '')
        rem = _format_tunnel_duration(tun.get('remaining_secs'))
        mapping = _format_tunnel_mapping(tun)
        label = str(tun.get('label') or '')
        if status == 'dropped' and tun.get('err') and not label:
            label = str(tun.get('err'))
        print(f'{tid:<10} {direction:<9} {status:<8} {rem:<7} {mapping:<42} {label}')
    return 0


def cmd_tunnel_extend(args: argparse.Namespace) -> int:
    target_host = _target_host_from_args(args)
    res = _rpc_call(
        _with_target_host({'op': 'tunnel_extend', 'id': args.id, 'ttl': args.ttl or ''}, target_host),
        timeout=8.0,
    )
    if args.json:
        print(json.dumps(res))
    elif res.get('ok'):
        tun = res.get('tunnel') or {}
        rem = _format_tunnel_duration(tun.get('remaining_secs'))
        print(f"Extended tunnel {tun.get('id', args.id)}: ttl {rem}")
    else:
        sys.stderr.write(f"kmux: {res.get('error')}\n")
    return 0 if res.get('ok') else 1


def cmd_tunnel_close(args: argparse.Namespace) -> int:
    if not args.all and not args.id:
        sys.stderr.write('kmux: specify a tunnel id or --all\n')
        return 2
    target_host = _target_host_from_args(args)
    req = _with_target_host(
        {'op': 'tunnel_close', 'id': args.id or '', 'all': bool(args.all)},
        target_host,
    )
    res = _rpc_call(req, timeout=10.0)
    if args.json:
        print(json.dumps(res))
    elif res.get('ok'):
        if args.all:
            cnt = int(res.get('count') or 0)
            print(f'Closed {cnt} tunnel(s).')
        else:
            print(f'Closed tunnel {args.id}.')
    else:
        sys.stderr.write(f"kmux: {res.get('error')}\n")
    return 0 if res.get('ok') else 1


def _strip_leading_dashdash(cmd: list[str] | None) -> list[str]:
    if not cmd:
        return []
    return cmd[1:] if cmd[0] == '--' else list(cmd)


def cmd_new_tab(args: argparse.Namespace) -> int:
    target_host = _target_host_from_args(args)
    req: dict[str, Any] = _with_target_host({
        'op': 'new_tab',
        'cwd': args.cwd or ('' if target_host else os.getcwd()),
        'title': args.title or '',
        'cmd': _strip_leading_dashdash(args.cmd),
        'env': _parse_env_pairs(args.env),
        'ephemeral': bool(args.ephemeral),
        'dont_take_focus': bool(args.dont_take_focus),
        'wait': bool(args.wait),
    }, target_host)
    location = (getattr(args, 'location', '') or '').strip().lower()
    if location:
        req['location'] = location
    target = (getattr(args, 'target', '') or '').strip()
    if target:
        req['target'] = target
    timeout = 3600.0 if args.wait else 18.0
    return _print_rpc_result(_rpc_call(req, timeout=timeout), args.json)


def cmd_split(args: argparse.Namespace) -> int:
    target_host = _target_host_from_args(args)
    req: dict[str, Any] = _with_target_host({
        'op': 'split',
        'dir': args.dir or 'down',
        'edge': args.edge or '',
        'bias': args.bias,
        'tab_bias': bool(getattr(args, 'tab_bias', False)),
        'zoom': bool(getattr(args, 'zoom', False)),
        'target': (getattr(args, 'target', '') or '').strip(),
        'cwd': args.cwd or ('' if target_host else os.getcwd()),
        'title': args.title or '',
        'cmd': _strip_leading_dashdash(args.cmd),
        'env': _parse_env_pairs(args.env),
        'ephemeral': bool(args.ephemeral),
        'dont_take_focus': bool(args.dont_take_focus),
        'wait': bool(args.wait),
    }, target_host)
    timeout = 3600.0 if args.wait else 18.0
    return _print_rpc_result(_rpc_call(req, timeout=timeout), args.json)


def _parse_overlay_dim(raw: str) -> int | str:
    """Parse an overlay dimension (`N` cells or `P%` of originating OS window)."""
    s = (raw or '').strip()
    if not s:
        raise argparse.ArgumentTypeError('size cannot be empty')
    if s.endswith('%'):
        num_s = s[:-1].strip()
        if not num_s:
            raise argparse.ArgumentTypeError(f'invalid percentage {raw!r}')
        try:
            pct = float(num_s)
        except ValueError as err:
            raise argparse.ArgumentTypeError(f'invalid percentage {raw!r}') from err
        if not math.isfinite(pct) or not (0.0 < pct <= 100.0):
            raise argparse.ArgumentTypeError(f'percentage must be in (0, 100], got {raw!r}')
        return f'{pct:g}%'
    if s.startswith('+'):
        s = s[1:]
    if not s.isdigit():
        raise argparse.ArgumentTypeError(
            f'expected positive integer cells or percentage (e.g. 60 or 80%), got {raw!r}'
        )
    val = int(s)
    if val <= 0:
        raise argparse.ArgumentTypeError(f'size must be > 0, got {raw!r}')
    return val


def cmd_overlay(args: argparse.Namespace) -> int:
    target_host = _target_host_from_args(args)
    req: dict[str, Any] = _with_target_host({
        'op': 'overlay',
        'cwd': args.cwd or ('' if target_host else os.getcwd()),
        'title': args.title or '',
        'cmd': _strip_leading_dashdash(args.cmd),
        'env': _parse_env_pairs(args.env),
        'ephemeral': bool(getattr(args, 'ephemeral', False)),
        'wait': bool(args.wait),
        'in_pane': bool(getattr(args, 'in_pane', False)),
        'in_tab': bool(getattr(args, 'in_tab', False)),
    }, target_host)
    if getattr(args, 'columns', None) is not None:
        req['columns'] = args.columns
    if getattr(args, 'lines', None) is not None:
        req['lines'] = args.lines
    timeout = 3600.0 if args.wait else 18.0
    return _print_rpc_result(_rpc_call(req, timeout=timeout), args.json)


def cmd_focus(args: argparse.Namespace) -> int:
    target_host = _target_host_from_args(args)
    return _print_rpc_result(
        _rpc_call(_with_target_host({'op': 'focus', 'target': args.target}, target_host)),
        args.json,
    )


def cmd_close(args: argparse.Namespace) -> int:
    target_host = _target_host_from_args(args)
    return _print_rpc_result(
        _rpc_call(_with_target_host({'op': 'close', 'target': args.target or ''}, target_host)),
        args.json,
    )


def _is_live_zmx_session(session: str) -> bool:
    sess = (session or '').strip()
    if not sess or sess.isdigit() or not _SESS_NAME_RE.match(sess):
        return False
    try:
        res = subprocess.run(
            [_find_zmx(), 'list', '--short'],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=2.0,
            env=_zmx_env(),
            check=False,
        )
        if res.returncode != 0:
            return False
        return any(ln.strip() == sess for ln in (res.stdout or '').splitlines())
    except Exception:
        return False


def cmd_set_var(args: argparse.Namespace) -> int:
    target_host = _target_host_from_args(args)
    raw_target = (args.target or '').strip()
    eff_target = (
        raw_target
        or os.environ.get('ZMX_SESSION')
        or os.environ.get('KMUX_SESSION')
        or os.environ.get('SHPOOL_SESSION')
        or ''
    ).strip()
    req = _with_target_host(
        {'op': 'set_var', 'key': args.key, 'value': args.value, 'target': raw_target},
        target_host,
    )
    res = _rpc_call(req)
    if not target_host:
        if res.get('ok'):
            resolved_sess = str(res.get('session') or '').strip()
            persist_sess = resolved_sess or (eff_target if not raw_target.isdigit() else '')
            if persist_sess and not persist_sess.isdigit():
                _persist_pane_var(persist_sess, args.key, args.value)
        else:
            err_msg = str(res.get('error') or '').lower()
            rejected_key = (
                'is not writable via set_var' in err_msg
                or 'missing key' in err_msg
                or 'missing target' in err_msg
            )
            target_not_found = 'not found on host' in err_msg
            if not rejected_key and eff_target and not eff_target.isdigit():
                # When Kitty is reachable and rejected an unknown target, only persist if it is
                # genuinely a live detached zmx session (never write junk files for typos).
                if not target_not_found or _is_live_zmx_session(eff_target):
                    _persist_pane_var(eff_target, args.key, args.value)
    return _print_rpc_result(res, args.json)


def _write_png_file(out_path: str, png_bytes: bytes, *, tag: str = 'pane') -> str:
    """Write ``png_bytes`` to ``out_path`` (atomically) or a 0600 temp file when omitted."""
    if out_path:
        expanded = os.path.abspath(os.path.expanduser(out_path))
        parent = os.path.dirname(expanded)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp_path = f'{expanded}.{os.getpid()}.tmp'
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, 'wb') as tf:
                tf.write(png_bytes)
            os.replace(tmp_path, expanded)
        except Exception:
            with suppress(OSError):
                os.unlink(tmp_path)
            raise
        return expanded
    safe_tag = re.sub(r'[^A-Za-z0-9_.-]+', '_', (tag or 'pane').strip()).strip('._')[:40] or 'pane'
    with tempfile.NamedTemporaryFile(prefix=f'kmux-screenshot-{safe_tag}-', suffix='.png', delete=False) as tf:
        tf.write(png_bytes)
        return os.path.abspath(tf.name)


def cmd_screenshot(args: argparse.Namespace) -> int:
    target_host = _target_host_from_args(args)
    out_path = (getattr(args, 'out', '') or '').strip()
    if out_path == '-' and args.json:
        sys.stderr.write('kmux: --out - cannot be combined with --json\n')
        return 2
    include_tab_bar = bool(getattr(args, 'include_tab_bar', False))
    scope = 'tab' if (bool(getattr(args, 'tab', False)) or include_tab_bar) else 'pane'
    req: dict[str, Any] = _with_target_host({
        'op': 'screenshot',
        'target': (getattr(args, 'target', '') or '').strip(),
        'scope': scope,
        'include_tab_bar': include_tab_bar,
        'focus': bool(getattr(args, 'focus', False)),
    }, target_host)
    if getattr(args, 'max_width', None) is not None:
        req['max_width'] = args.max_width
    if getattr(args, 'scale', None) is not None:
        req['scale'] = args.scale
    if getattr(args, 'timeout', None) is not None:
        req['timeout'] = args.timeout
    rpc_timeout = max(20.0, float(getattr(args, 'timeout', None) or 8.0) + 15.0)

    res = _rpc_call(req, timeout=rpc_timeout, max_response_bytes=_SCREENSHOT_MAX_RESPONSE_BYTES)
    if not res.get('ok'):
        return _print_rpc_result(res, args.json)

    raw_b64 = res.pop('png_b64', '')
    if not isinstance(raw_b64, str) or not raw_b64:
        return _print_rpc_result({'ok': False, 'error': 'missing screenshot image data in response'}, args.json)
    try:
        png_bytes = base64.b64decode(raw_b64, validate=True)
    except Exception as err:
        return _print_rpc_result({'ok': False, 'error': f'invalid screenshot base64 payload: {err}'}, args.json)
    if not png_bytes.startswith(b'\x89PNG\r\n\x1a\n'):
        return _print_rpc_result({'ok': False, 'error': 'invalid PNG payload returned by Kitty'}, args.json)

    if out_path == '-':
        try:
            sys.stdout.buffer.write(png_bytes)
            sys.stdout.buffer.flush()
        except OSError as err:
            sys.stderr.write(f'kmux: failed to write PNG to stdout: {err}\n')
            return 1
        return 0

    tag = str(res.get('session') or req['target'] or scope)
    try:
        saved_path = _write_png_file(out_path, png_bytes, tag=tag)
    except OSError as err:
        return _print_rpc_result({'ok': False, 'error': f'failed to write screenshot: {err}'}, args.json)

    res['path'] = saved_path
    res['bytes'] = len(png_bytes)
    if args.json:
        print(json.dumps(res))
    else:
        print(saved_path)
    return 0


def _add_host_arg(sp: argparse.ArgumentParser) -> None:
    sp.add_argument(
        '-H',
        '--host',
        default='',
        help='Target host or alias via Kitty bridge (e.g. "local" or a configured host alias)',
    )


class _KmuxSubParser(argparse.ArgumentParser):
    """Subparser that can opt into ``parse_known_intermixed_args``.

    On Python < 3.12 (bpo-15112), ``parse_known_args`` greedily matches a
    0-length ``nargs='*'`` positional before a subsequent optional flag,
    breaking invocations like ``kmux send <session> --no-enter hello world``.
    """

    _intermixed_enabled: bool = False
    _in_intermixed: bool = False

    def parse_known_args(
        self,
        args: Any = None,
        namespace: argparse.Namespace | None = None,
    ) -> tuple[argparse.Namespace, list[str]]:
        if self._intermixed_enabled and not self._in_intermixed:
            self._in_intermixed = True
            try:
                return self.parse_known_intermixed_args(args, namespace)
            finally:
                self._in_intermixed = False
        return super().parse_known_args(args, namespace)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog='kmux',
        description='kitty-mux server-side CLI, raw-SSH attach picker & UI bridge (bare `kmux` opens attach picker on a TTY)',
    )
    p.add_argument('--version', action='version', version=f'kmux {KMUX_CTL_VERSION}')
    p.add_argument(
        '-H',
        '--host',
        dest='global_host',
        default='',
        help='Target host or alias via Kitty bridge (may be passed before or after the subcommand)',
    )
    sub = p.add_subparsers(dest='subcmd', required=False, parser_class=_KmuxSubParser)

    sp_hosts = sub.add_parser('hosts', help='List reachable hosts and allowed cross-host ops (UI bridge)')
    sp_hosts.add_argument('--json', action='store_true')
    sp_hosts.set_defaults(func=cmd_hosts)

    sp_ls = sub.add_parser('ls', help='List panes in current workspace (0-RTT local, or via Kitty with --host)')
    sp_ls.add_argument('--all', action='store_true', help='List panes across all workspaces on the target host')
    sp_ls.add_argument(
        '--with-status',
        action='store_true',
        help='Merge live Kitty OSC 7501 program_status over the UI bridge when attached (omitted gracefully when detached)',
    )
    _add_host_arg(sp_ls)
    sp_ls.add_argument('--json', action='store_true')
    sp_ls.set_defaults(func=cmd_ls)

    sp_att = sub.add_parser(
        'attach',
        aliases=['a'],
        help='Interactive workspace/tab/pane picker for raw-SSH zmx attach (0-RTT local)',
    )
    sp_att.add_argument('query', nargs='*', help='Optional session/workspace/tab/cwd query (attaches directly on unique match)')
    sp_att.add_argument('--all', action='store_true', help='Include aux panes and stopped manifest panes')
    sp_att.add_argument('--once', action='store_true', help='Exit to shell after detaching instead of returning to picker')
    sp_att.add_argument('--no-preview', action='store_true', help='Start with live screen preview hidden')
    sp_att.set_defaults(func=cmd_attach)

    sp_cap = sub.add_parser('capture', help='Capture pane history via zmx (0-RTT local, or via Kitty with --host)')
    sp_cap.add_argument('session', help='zmx session name (or Kitty window ID / win:<id> with --host)')
    _add_host_arg(sp_cap)
    sp_cap.add_argument('--ansi', action='store_true', help='Include ANSI/VT escape sequences (zmx --vt)')
    sp_cap.add_argument('--screen', action='store_true', help='Capture only the active screen grid (zmx --screen)')
    sp_cap.add_argument('--scrollback', type=int, default=None, help='Include up to N scrollback rows (zmx --scrollback N)')
    sp_cap.add_argument('--lines', type=int, default=0)
    sp_cap.set_defaults(func=cmd_capture)

    sp_send = sub.add_parser('send', help='Send raw bytes/input to pane PTY via zmx send (0-RTT local, or via Kitty with --host)')
    sp_send._intermixed_enabled = True
    sp_send.add_argument('session', help='zmx session name (or Kitty window ID / win:<id> with --host)')
    _add_host_arg(sp_send)
    sp_send.add_argument('--no-enter', action='store_true', help='Do not append \\r after positional text')
    sp_send.add_argument('text', nargs='*')
    sp_send.set_defaults(func=cmd_send)

    sp_wait = sub.add_parser('wait', help='Wait for pane command via zmx wait (0-RTT local, or via Kitty with --host)')
    sp_wait.add_argument('session', help='zmx session name')
    _add_host_arg(sp_wait)
    sp_wait.add_argument('--timeout', type=float, default=None, help='Optional timeout in seconds')
    sp_wait.set_defaults(func=cmd_wait)

    sp_ping = sub.add_parser('ping', help='Check live Kitty UI bridge connection')
    _add_host_arg(sp_ping)
    sp_ping.add_argument('--json', action='store_true')
    sp_ping.set_defaults(func=cmd_ping)

    sp_tab = sub.add_parser('new-tab', help='Open a new tab in Kitty (UI bridge)')
    _add_host_arg(sp_tab)
    sp_tab.add_argument(
        '--location',
        choices=('after', 'before', 'first', 'last', 'neighbor'),
        default='',
        help='Where to place the new tab in the session: after (or neighbor), before, first, or last (default: last)',
    )
    sp_tab.add_argument(
        '--target',
        default='',
        help='Optional target session/pane to anchor tab placement and workspace (defaults to caller pane)',
    )
    sp_tab.add_argument('--cwd', default='')
    sp_tab.add_argument('--title', default='')
    sp_tab.add_argument('--env', action='append', default=[])
    sp_tab.add_argument('--ephemeral', action='store_true')
    sp_tab.add_argument('--dont-take-focus', action='store_true')
    sp_tab.add_argument('--wait', action='store_true')
    sp_tab.add_argument('--json', action='store_true')
    sp_tab.add_argument('cmd', nargs=argparse.REMAINDER)
    sp_tab.set_defaults(func=cmd_new_tab)

    sp_split = sub.add_parser('split', help='Open a split pane in Kitty (UI bridge)')
    _add_host_arg(sp_split)
    sp_split.add_argument('--dir', choices=('left', 'right', 'up', 'down'), default='down')
    sp_split.add_argument('--edge', choices=('top', 'bottom', 'left', 'right', ''), default='')
    sp_split.add_argument('--bias', type=int, default=None)
    sp_split.add_argument(
        '--tab-bias',
        action='store_true',
        help='Interpret --bias as percentage of the full tab along the split axis and insert between target and sibling panes',
    )
    sp_split.add_argument(
        '--zoom',
        action='store_true',
        help='Immediately zoom the tab (stack layout, same as Cmd+Z) onto the new split pane (ignored with --dont-take-focus)',
    )
    sp_split.add_argument(
        '--target',
        default='',
        help='Optional target session/pane to split next to (defaults to caller pane)',
    )
    sp_split.add_argument('--cwd', default='')
    sp_split.add_argument('--title', default='')
    sp_split.add_argument('--env', action='append', default=[])
    sp_split.add_argument('--ephemeral', action='store_true')
    sp_split.add_argument('--dont-take-focus', action='store_true')
    sp_split.add_argument('--wait', action='store_true')
    sp_split.add_argument('--json', action='store_true')
    sp_split.add_argument('cmd', nargs=argparse.REMAINDER)
    sp_split.set_defaults(func=cmd_split)

    sp_ov = sub.add_parser('overlay', help='Open a modal overlay popup in Kitty (UI bridge)')
    _add_host_arg(sp_ov)
    sp_ov.add_argument(
        '--columns',
        '--width',
        dest='columns',
        type=_parse_overlay_dim,
        default=None,
        help='Floating popup width in cells (e.g. 60) or percentage of originating OS window (e.g. 80%%)',
    )
    sp_ov.add_argument(
        '--lines',
        '--height',
        dest='lines',
        type=_parse_overlay_dim,
        default=None,
        help='Floating popup height in content rows (e.g. 5) or percentage of originating OS window (e.g. 60%%)',
    )
    sp_ov.add_argument('--cwd', default='')
    sp_ov.add_argument('--title', default='')
    sp_ov.add_argument('--env', action='append', default=[])
    ov_mode = sp_ov.add_mutually_exclusive_group()
    ov_mode.add_argument(
        '--in-pane',
        action='store_true',
        help='Overlay directly over the originating pane (Kitty --type=overlay) instead of a floating popup',
    )
    ov_mode.add_argument(
        '--in-tab',
        action='store_true',
        help='Overlay across the entire originating tab (all splits) instead of a floating popup',
    )
    sp_ov.add_argument('--ephemeral', action='store_true', help='Run ephemerally without zmx persistence (automatic when --wait is set)')
    sp_ov.add_argument('--wait', action='store_true')
    sp_ov.add_argument('--json', action='store_true')
    sp_ov.add_argument('cmd', nargs=argparse.REMAINDER)
    sp_ov.set_defaults(func=cmd_overlay)

    sp_foc = sub.add_parser('focus', help='Focus a session/pane on the target host (UI bridge)')
    sp_foc.add_argument('target')
    _add_host_arg(sp_foc)
    sp_foc.add_argument('--json', action='store_true')
    sp_foc.set_defaults(func=cmd_focus)

    sp_cls = sub.add_parser('close', help='Close a pane on the target host (UI bridge)')
    sp_cls.add_argument('target', nargs='?', default='')
    _add_host_arg(sp_cls)
    sp_cls.add_argument('--json', action='store_true')
    sp_cls.set_defaults(func=cmd_close)

    sp_var = sub.add_parser('set-var', help='Set Kitty user_var on target pane (UI bridge)')
    sp_var.add_argument('key')
    sp_var.add_argument('value')
    sp_var.add_argument('--target', default='')
    _add_host_arg(sp_var)
    sp_var.add_argument('--json', action='store_true')
    sp_var.set_defaults(func=cmd_set_var)

    sp_shot = sub.add_parser(
        'screenshot',
        help='Capture a PNG screenshot of a pane or tab in Kitty, including inactive tabs and optional tab bar (UI bridge)',
    )
    sp_shot.add_argument(
        'target',
        nargs='?',
        default='',
        help='Optional session, Kitty window ID, tab ID, or workspace name/ID on the target host (defaults to caller pane)',
    )
    _add_host_arg(sp_shot)
    sp_shot.add_argument('--tab', action='store_true', help='Capture the entire tab (all splits) instead of only the target pane')
    sp_shot.add_argument(
        '--tab-bar',
        '--include-tab-bar',
        dest='include_tab_bar',
        action='store_true',
        help='Include the Kitty tab bar in the screenshot (implies --tab)',
    )
    sp_shot.add_argument(
        '-o',
        '--out',
        default='',
        help='Output PNG path ("-" writes raw PNG bytes to stdout; when omitted, saves to a 0600 temp file and prints its path)',
    )
    sp_shot.add_argument('--max-width', type=int, default=None, help='Optional aspect-preserving max pixel width (16..16384)')
    sp_shot.add_argument('--scale', type=float, default=None, help='Optional aspect-preserving scale factor (0.05..4.0)')
    sp_shot.add_argument(
        '--focus',
        action='store_true',
        help='Keep target tab/pane focused instead of restoring the previously active tab/pane',
    )
    sp_shot.add_argument('--timeout', type=float, default=None, help='Optional capture timeout in seconds (1..30, default 8)')
    sp_shot.add_argument('--json', action='store_true', help='Output JSON metadata (including saved file path)')
    sp_shot.set_defaults(func=cmd_screenshot)

    sp_tun = sub.add_parser(
        'tunnel',
        help='Manage ephemeral TTL-scoped SSH port forwards via Kitty (UI bridge)',
    )
    tun_sub = sp_tun.add_subparsers(dest='tunnel_subcmd', required=False)

    sp_tun_open = tun_sub.add_parser('open', help='Open an ephemeral loopback-only SSH tunnel')
    dir_grp = sp_tun_open.add_mutually_exclusive_group(required=True)
    dir_grp.add_argument(
        '--to-local',
        '--expose',
        dest='to_local',
        type=int,
        default=None,
        metavar='REMOTE_PORT',
        help='Expose a remote loopback port on the local machine (SSH -L)',
    )
    dir_grp.add_argument(
        '--to-remote',
        '--reverse',
        dest='to_remote',
        type=int,
        default=None,
        metavar='LOCAL_PORT',
        help='Expose an allowlisted local loopback port on the remote host (SSH -R)',
    )
    sp_tun_open.add_argument(
        '--local-port',
        type=int,
        default=None,
        help='Local listen port for --to-local (0 to auto-allocate; defaults to remote port, falling back to 0 if busy)',
    )
    sp_tun_open.add_argument(
        '--remote-port',
        type=int,
        default=None,
        help='Remote listen port for --to-remote (0 to auto-allocate; defaults to local port)',
    )
    sp_tun_open.add_argument('--ttl', default='', help='Tunnel lifetime, e.g. 30m, 2h (default 1h, capped by [tunnels].max_ttl)')
    sp_tun_open.add_argument('--label', default='', help='Optional short description shown in listings and panels')
    sp_tun_open.add_argument('--wait', action='store_true', help='Stay alive until interrupted/closed, closing the tunnel on exit')
    _add_host_arg(sp_tun_open)
    sp_tun_open.add_argument('--json', action='store_true', help='Output JSON metadata')
    sp_tun_open.set_defaults(func=cmd_tunnel_open)

    sp_tun_ls = tun_sub.add_parser('ls', aliases=['list'], help='List active ephemeral SSH tunnels')
    _add_host_arg(sp_tun_ls)
    sp_tun_ls.add_argument('--json', action='store_true', help='Output JSON')
    sp_tun_ls.set_defaults(func=cmd_tunnel_ls)

    sp_tun_ext = tun_sub.add_parser('extend', help='Extend a live tunnel TTL (capped by [tunnels].max_ttl)')
    sp_tun_ext.add_argument('id', help='Tunnel ID')
    sp_tun_ext.add_argument('--ttl', default='', help='Duration to add (e.g. 1h; defaults to [tunnels].default_ttl)')
    _add_host_arg(sp_tun_ext)
    sp_tun_ext.add_argument('--json', action='store_true', help='Output JSON')
    sp_tun_ext.set_defaults(func=cmd_tunnel_extend)

    sp_tun_cls = tun_sub.add_parser('close', aliases=['rm'], help='Close one or all ephemeral SSH tunnels')
    sp_tun_cls.add_argument('id', nargs='?', default='', help='Tunnel ID to close')
    sp_tun_cls.add_argument('--all', action='store_true', help='Close all tunnels visible to this caller')
    _add_host_arg(sp_tun_cls)
    sp_tun_cls.add_argument('--json', action='store_true', help='Output JSON')
    sp_tun_cls.set_defaults(func=cmd_tunnel_close)

    def _cmd_tunnel_help(_args: argparse.Namespace) -> int:
        sp_tun.print_help()
        return 2

    sp_tun.set_defaults(func=_cmd_tunnel_help)

    args = p.parse_args(argv)
    if not args.subcmd:
        if sys.stdin.isatty() and sys.stdout.isatty():
            return cmd_attach(argparse.Namespace(query=[], all=False, once=False, no_preview=False))
        p.print_help()
        return 2
    return int(args.func(args))


if __name__ == '__main__':
    sys.exit(main())
