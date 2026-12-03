#!/usr/bin/env python3
"""kmux-ctl — Server-side CLI & Kitty UI bridge for kitty-mux.

0-RTT local server-side commands (work headless, even when detached):
  kmux-ctl ls [--all] [--json]
  kmux-ctl capture <session> [--ansi] [--lines N]
  kmux-ctl send <session> [--no-enter] <text...>
  kmux-ctl wait <session>

Kitty UI bridge commands (over SSH-forwarded Unix socket, host-scoped):
  kmux-ctl ping [--json]
  kmux-ctl new-tab [--cwd DIR] [--title TITLE] [--ephemeral] [--dont-take-focus] [--wait] [-- CMD...]
  kmux-ctl split [--dir left|right|up|down] [--edge top|bottom|left|right] [--bias PCT]
                 [--cwd DIR] [--title TITLE] [--dont-take-focus] [--ephemeral] [--wait] [-- CMD...]
  kmux-ctl overlay [--cwd DIR] [--title TITLE] [--wait] [-- CMD...]
  kmux-ctl focus <session_or_ws>
  kmux-ctl close [session]
  kmux-ctl set-var <key> <value> [--target SESSION]
"""

from __future__ import annotations

import argparse
from contextlib import suppress
import fcntl
import glob
import json
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
from typing import Any
import urllib.parse

KMUX_CTL_VERSION = '2'

# Durable per-session pane vars persisted server-side so badges & notification
# state survive Kitty restarts, workspace reattach, and headless background updates.
PERSISTED_PANE_VARS: frozenset[str] = frozenset((
    'pin_icon',
    'pin_badge',
    'tab_badge',
    'notify_priority',
    'notify_suppress',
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


def _rpc_call(req: dict[str, Any], timeout: float = 18.0, sock_path: str = '') -> dict[str, Any]:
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
        elif not req.get('caller_token') and not req.get('caller_session'):
            cwid = (os.environ.get('KITTY_WINDOW_ID') or '').strip()
            if cwid.isdigit():
                req['caller_wid'] = int(cwid)

    raw = (json.dumps(req, separators=(',', ':')) + '\n').encode('utf-8')
    idempotent = req.get('op') in ('ping', 'set_var')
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
        eff_timeout = min(timeout, 2.0) if (idempotent and has_more) else timeout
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
                buf = b''
                while b'\n' not in buf and len(buf) < 1048576:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
            except OSError as err:
                if idempotent and has_more:
                    last_err = f'{path}: {err}'
                    continue
                return {'ok': False, 'error': f'{path}: {err}'}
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


def _zmx_list_map() -> dict[str, dict[str, Any]]:
    try:
        res = subprocess.run(
            [_find_zmx(), 'list'],
            capture_output=True,
            text=True,
            timeout=3,
            env=_zmx_env(),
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


def _proc_session_info(live: dict[str, dict[str, Any]] | None = None) -> dict[str, dict[str, Any]]:
    """Best-effort scan mapping ZMX_SESSION -> {pid, cwd, cmd} (Linux `/proc` + macOS `ps`/`lsof`)."""
    if not os.path.isdir('/proc'):
        return _proc_session_info_macos(live if live is not None else _zmx_list_map())
    uid = os.getuid()
    by_sess: dict[str, dict[str, Any]] = {}
    fuse_mounts: tuple[str, ...] | None = None
    for entry in os.listdir('/proc'):
        if not entry.isdigit():
            continue
        pdir = os.path.join('/proc', entry)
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
        if not sess:
            continue
        pid = int(entry)
        cwd = ''
        cmd = ''
        try:
            cwd = os.readlink(os.path.join(pdir, 'cwd'))
            if cwd.startswith('/') and not cwd.endswith(' (deleted)') and not os.path.isdir(cwd):
                if fuse_mounts is None:
                    fuse_mounts = _read_fuse_mountpoints()
                for mp in fuse_mounts:
                    cand = f'{mp}{cwd}'
                    if os.path.isdir(cand):
                        cwd = cand
                        break
        except OSError:
            pass
        try:
            with open(os.path.join(pdir, 'comm'), encoding='utf-8') as f:
                cmd = f.read().strip()
        except OSError:
            pass
        prev = by_sess.get(sess)
        # Highest PID in the session is typically the foreground child process
        if prev is None or pid > prev['pid']:
            by_sess[sess] = {'pid': pid, 'cwd': cwd, 'cmd': cmd}
    return by_sess


def cmd_ls(args: argparse.Namespace) -> int:
    live = _zmx_list_map()
    proc_info = _proc_session_info(live)
    cur_sess = (os.environ.get('ZMX_SESSION') or os.environ.get('KMUX_SESSION') or '').strip()
    cur_ws = (os.environ.get('KMUX_WS_ID') or '').strip()
    if not cur_ws and cur_sess.startswith('kmux_'):
        parts = cur_sess.split('_')
        if len(parts) >= 3:
            cur_ws = parts[1]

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
            if not args.all and cur_ws and ws_id != cur_ws:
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
                        'is_current': bool(cur_sess and sess == cur_sess),
                        'is_active_tab': (tidx == active_tidx),
                        'is_active_pane': (pn.get('id') == active_pid),
                    })

    if args.json:
        print(json.dumps({'ok': True, 'panes': rows}, indent=2))
        return 0

    if not rows:
        print('No panes found.')
        return 0
    for r in rows:
        mark = '*' if r['is_current'] else ' '
        st = 'attached' if r['attached'] else ('detached' if r['live'] else 'stopped')
        print(
            f"{mark} {r['ws_name']}[{r['tab_idx']+1}]  {r['session']:<16}  "
            f"{r['fg_cmd'] or '-':<14}  {st:<8}  {r['cwd']}"
        )
    return 0


def cmd_capture(args: argparse.Namespace) -> int:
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
    zmx_cmd = [_find_zmx(), 'send', args.session]
    res = subprocess.run(zmx_cmd, input=payload, capture_output=True, env=_zmx_env(), check=False)
    if res.returncode != 0:
        err = res.stderr.decode('utf-8', errors='replace') if res.stderr else ''
        sys.stderr.write(err or f'zmx send failed ({res.returncode})\n')
        return res.returncode
    return 0


def cmd_wait(args: argparse.Namespace) -> int:
    res = subprocess.run([_find_zmx(), 'wait', args.session], env=_zmx_env(), check=False)
    return res.returncode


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
        sys.stderr.write(f"kmux-ctl: {res.get('error', 'unknown error')}\n")
    if not res.get('ok'):
        return 1
    if 'waited' in res:
        if not res.get('waited'):
            return 1
        code = res.get('exit_code')
        if isinstance(code, int) and not isinstance(code, bool):
            return code
    return 0


def cmd_ping(args: argparse.Namespace) -> int:
    res = _rpc_call({'op': 'ping'}, timeout=5.0)
    if args.json:
        print(json.dumps(res))
    elif res.get('ok'):
        print(f"ok host={res.get('host')} kitty_pid={res.get('kitty_pid')} windows={res.get('windows')}")
    else:
        sys.stderr.write(f"kmux-ctl: {res.get('error')}\n")
    return 0 if res.get('ok') else 1


def _strip_leading_dashdash(cmd: list[str] | None) -> list[str]:
    if not cmd:
        return []
    return cmd[1:] if cmd[0] == '--' else list(cmd)


def cmd_new_tab(args: argparse.Namespace) -> int:
    req: dict[str, Any] = {
        'op': 'new_tab',
        'cwd': args.cwd or os.getcwd(),
        'title': args.title or '',
        'cmd': _strip_leading_dashdash(args.cmd),
        'env': _parse_env_pairs(args.env),
        'ephemeral': bool(args.ephemeral),
        'dont_take_focus': bool(args.dont_take_focus),
        'wait': bool(args.wait),
    }
    timeout = 3600.0 if args.wait else 18.0
    return _print_rpc_result(_rpc_call(req, timeout=timeout), args.json)


def cmd_split(args: argparse.Namespace) -> int:
    req: dict[str, Any] = {
        'op': 'split',
        'dir': args.dir or 'down',
        'edge': args.edge or '',
        'bias': args.bias,
        'cwd': args.cwd or os.getcwd(),
        'title': args.title or '',
        'cmd': _strip_leading_dashdash(args.cmd),
        'env': _parse_env_pairs(args.env),
        'ephemeral': bool(args.ephemeral),
        'dont_take_focus': bool(args.dont_take_focus),
        'wait': bool(args.wait),
    }
    timeout = 3600.0 if args.wait else 18.0
    return _print_rpc_result(_rpc_call(req, timeout=timeout), args.json)


def cmd_overlay(args: argparse.Namespace) -> int:
    req: dict[str, Any] = {
        'op': 'overlay',
        'cwd': args.cwd or os.getcwd(),
        'title': args.title or '',
        'cmd': _strip_leading_dashdash(args.cmd),
        'env': _parse_env_pairs(args.env),
        'wait': bool(args.wait),
        'in_pane': bool(getattr(args, 'in_pane', False)),
    }
    timeout = 3600.0 if args.wait else 18.0
    return _print_rpc_result(_rpc_call(req, timeout=timeout), args.json)


def cmd_focus(args: argparse.Namespace) -> int:
    return _print_rpc_result(_rpc_call({'op': 'focus', 'target': args.target}), args.json)


def cmd_close(args: argparse.Namespace) -> int:
    return _print_rpc_result(_rpc_call({'op': 'close', 'target': args.target or ''}), args.json)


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
    raw_target = (args.target or '').strip()
    eff_target = (
        raw_target
        or os.environ.get('ZMX_SESSION')
        or os.environ.get('KMUX_SESSION')
        or os.environ.get('SHPOOL_SESSION')
        or ''
    ).strip()
    req = {'op': 'set_var', 'key': args.key, 'value': args.value, 'target': raw_target}
    res = _rpc_call(req)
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


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog='kmux-ctl', description='kitty-mux server-side CLI & UI bridge')
    p.add_argument('--version', action='version', version=f'kmux-ctl {KMUX_CTL_VERSION}')
    sub = p.add_subparsers(dest='subcmd', required=True)

    sp_ls = sub.add_parser('ls', help='List panes in current workspace (0-RTT local)')
    sp_ls.add_argument('--all', action='store_true', help='List panes across all workspaces on this host')
    sp_ls.add_argument('--json', action='store_true')
    sp_ls.set_defaults(func=cmd_ls)

    sp_cap = sub.add_parser('capture', help='Capture pane history via zmx (0-RTT local)')
    sp_cap.add_argument('session')
    sp_cap.add_argument('--ansi', action='store_true', help='Include ANSI/VT escape sequences (zmx --vt)')
    sp_cap.add_argument('--screen', action='store_true', help='Capture only the active screen grid (zmx --screen)')
    sp_cap.add_argument('--scrollback', type=int, default=None, help='Include up to N scrollback rows (zmx --scrollback N)')
    sp_cap.add_argument('--lines', type=int, default=0)
    sp_cap.set_defaults(func=cmd_capture)

    sp_send = sub.add_parser('send', help='Send raw bytes/input to pane PTY via zmx send (0-RTT local)')
    sp_send.add_argument('session')
    sp_send.add_argument('--no-enter', action='store_true', help='Do not append \\r after positional text')
    sp_send.add_argument('text', nargs='*')
    sp_send.set_defaults(func=cmd_send)

    sp_wait = sub.add_parser('wait', help='Wait for pane command via zmx wait (0-RTT local)')
    sp_wait.add_argument('session')
    sp_wait.set_defaults(func=cmd_wait)

    sp_ping = sub.add_parser('ping', help='Check live Kitty UI bridge connection')
    sp_ping.add_argument('--json', action='store_true')
    sp_ping.set_defaults(func=cmd_ping)

    sp_tab = sub.add_parser('new-tab', help='Open a new tab in Kitty (UI bridge)')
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
    sp_split.add_argument('--dir', choices=('left', 'right', 'up', 'down'), default='down')
    sp_split.add_argument('--edge', choices=('top', 'bottom', 'left', 'right', ''), default='')
    sp_split.add_argument('--bias', type=int, default=None)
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
    sp_ov.add_argument('--cwd', default='')
    sp_ov.add_argument('--title', default='')
    sp_ov.add_argument('--env', action='append', default=[])
    sp_ov.add_argument('--in-pane', action='store_true', help='Overlay directly over the originating pane (Kitty --type=overlay) instead of a floating popup')
    sp_ov.add_argument('--wait', action='store_true')
    sp_ov.add_argument('--json', action='store_true')
    sp_ov.add_argument('cmd', nargs=argparse.REMAINDER)
    sp_ov.set_defaults(func=cmd_overlay)

    sp_foc = sub.add_parser('focus', help='Focus a session/pane on the same host (UI bridge)')
    sp_foc.add_argument('target')
    sp_foc.add_argument('--json', action='store_true')
    sp_foc.set_defaults(func=cmd_focus)

    sp_cls = sub.add_parser('close', help='Close a pane on the same host (UI bridge)')
    sp_cls.add_argument('target', nargs='?', default='')
    sp_cls.add_argument('--json', action='store_true')
    sp_cls.set_defaults(func=cmd_close)

    sp_var = sub.add_parser('set-var', help='Set Kitty user_var on target pane (UI bridge)')
    sp_var.add_argument('key')
    sp_var.add_argument('value')
    sp_var.add_argument('--target', default='')
    sp_var.add_argument('--json', action='store_true')
    sp_var.set_defaults(func=cmd_set_var)

    args = p.parse_args(argv)
    return int(args.func(args))


if __name__ == '__main__':
    sys.exit(main())
