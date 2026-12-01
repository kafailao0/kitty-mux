"""Async local/remote telemetry, notifications, tab-bar visibility, and remote context helpers."""

from __future__ import annotations

import base64
from contextlib import suppress
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.parse

from . import config as mux_config
from . import remote_context
from . import ssh_util
from . import state as _ws_state
from . import zmx

# Telemetry polling intervals (seconds)
TELEMETRY_POLL_INTERVAL = 4.0
TELEMETRY_STALE_AFTER = 45.0
REMOTE_POLL_WAIT_SECS = 4.0
LOCAL_HOST_KEY = '__local__'

SSH_BIN = ssh_util.get_ssh_bin()
LOCAL_HOST_ALIAS = ssh_util.LOCAL_HOST_ALIAS
is_local_host = ssh_util.is_local_host
is_control_master_alive = ssh_util.is_control_master_alive

_LOCK = threading.Lock()
# key (host or LOCAL_HOST_KEY) -> {cpu_pct, ram_pct, disk_pct, load1, os_id, session_cwds, ws_owners, updated_at, ok}
_TELEMETRY: dict[str, dict[str, Any]] = {}
# host -> (prev_total, prev_idle) for exact Linux /proc/stat CPU% deltas
_CPU_PREV: dict[str, tuple[int, int]] = {}
_POLL_HOSTS: set[str] = set()
_REMOTE_INFLIGHT: set[str] = set()
_TELEMETRY_VERSION = 0
_POLLER_STARTED = False
_POLLER_THREAD: threading.Thread | None = None
_POLL_EVENT = threading.Event()
_STOP_EVENT = threading.Event()

# window_id -> {title, body, kind, ts}
_NOTIFICATIONS: dict[int, dict[str, Any]] = {}

# tab_id -> bool (True = force hidden, False = force shown; absent = auto)
_TAB_BAR_OVERRIDES: dict[int, bool] = {}


def set_tab_bar_override(tab_id: int, hidden: bool | None) -> None:
    with _LOCK:
        if hidden is None:
            _TAB_BAR_OVERRIDES.pop(tab_id, None)
        else:
            _TAB_BAR_OVERRIDES[tab_id] = bool(hidden)


def get_tab_bar_override(tab_id: int) -> bool | None:
    with _LOCK:
        return _TAB_BAR_OVERRIDES.get(tab_id)


def prune_tab_bar_overrides(active_tab_ids: set[int]) -> None:
    with _LOCK:
        stale = [tid for tid in _TAB_BAR_OVERRIDES if tid not in active_tab_ids]
        for tid in stale:
            del _TAB_BAR_OVERRIDES[tid]


def _auto_hide_patterns() -> tuple[str, ...]:
    cfg = mux_config.load_config()
    raw = ((cfg.get('statusbar') or {}).get('auto_hide_patterns') or ())
    return tuple(str(p) for p in raw if p)


def is_window_auto_hide_bar(window: Any) -> bool:
    """Return True if this window explicitly opted into hide_tab_bar or matches configured patterns."""
    if window is None or getattr(window, 'destroyed', False):
        return False
    uv = getattr(window, 'user_vars', None) or {}
    if uv.get('hide_tab_bar') in ('1', 'true', 'yes'):
        return True
    patterns = _auto_hide_patterns()
    if not patterns:
        return False
    child = getattr(window, 'child', None)
    if child is None:
        return False

    def _matches(argv: list[str] | tuple[str, ...] | None) -> bool:
        if not argv:
            return False
        for arg in argv:
            s = str(arg)
            for pat in patterns:
                if pat in s:
                    return True
        return False

    for proc in getattr(child, 'foreground_processes', None) or ():
        if _matches(proc.get('cmdline')):
            return True
    if _matches(getattr(child, 'argv', None)):
        return True
    return False


def should_hide_tab_bar_for_tab(tab: Any) -> bool:
    """Decide whether Kitty's bottom bar should be hidden when `tab` is active."""
    if tab is None:
        return False
    tab_id = getattr(tab, 'id', None)
    if tab_id is not None:
        override = get_tab_bar_override(tab_id)
        if override is not None:
            return override
    windows = getattr(tab, 'windows', None)
    if windows is not None:
        for w in windows:
            if is_window_auto_hide_bar(w):
                return True
    return False


def apply_tab_bar_visibility_for_tm(tm: Any, should_hide: bool) -> bool:
    """Apply per-OS-window tab bar visibility cleanly without affecting other OS windows."""
    if tm is None:
        return False
    desired = bool(should_hide)
    if bool(getattr(tm, 'tab_bar_hidden', False)) == desired:
        return False
    tm.tab_bar_hidden = desired
    tm.mark_tab_bar_dirty()
    if not desired:
        tm.update_tab_bar_data()
        tm.layout_tab_bar()
    tm.resize()
    return True


def sync_all_tab_bars(boss: Any) -> None:
    """Sync per-OS-window tab bar visibility based on each OS window's active tab."""
    if boss is None:
        return
    live_tab_ids: set[int] = set()
    for tm in boss.all_tab_managers:
        if tm is None:
            continue
        for t in getattr(tm, 'tabs', ()):
            tid = getattr(t, 'id', None)
            if tid is not None:
                live_tab_ids.add(tid)
        active_tab = getattr(tm, 'active_tab', None)
        should_hide = should_hide_tab_bar_for_tab(active_tab)
        apply_tab_bar_visibility_for_tm(tm, should_hide)
    prune_tab_bar_overrides(live_tab_ids)


def get_telemetry_version() -> int:
    with _LOCK:
        return _TELEMETRY_VERSION


def get_host_telemetry(host: str | None) -> dict[str, Any] | None:
    key = host if (host and not is_local_host(host)) else LOCAL_HOST_KEY
    now = time.monotonic()
    with _LOCK:
        entry = _TELEMETRY.get(key)
        if not entry:
            return None
        if now - entry.get('updated_at', 0.0) > TELEMETRY_STALE_AFTER:
            return None
        return dict(entry)


def ensure_poller_started() -> None:
    global _POLLER_STARTED, _POLLER_THREAD
    with _LOCK:
        if not _POLLER_STARTED:
            _POLLER_STARTED = True
            t = threading.Thread(target=_telemetry_loop, name='kitty-mux-telemetry', daemon=True)
            _POLLER_THREAD = t
            t.start()


def register_poll_hosts(hosts: set[str]) -> None:
    """Update the set of active remote hosts to poll asynchronously (always polls local too)."""
    ensure_poller_started()
    clean = {h.strip() for h in hosts if h and h.strip() and not is_local_host(h)}
    should_wake = False
    with _LOCK:
        if clean - _POLL_HOSTS:
            should_wake = True
        _POLL_HOSTS.clear()
        _POLL_HOSTS.update(clean)
    if should_wake:
        _POLL_EVENT.set()


def request_telemetry_poll() -> None:
    ensure_poller_started()
    _POLL_EVENT.set()


def clear_telemetry_cache() -> None:
    global _TELEMETRY_VERSION
    with _LOCK:
        _TELEMETRY.clear()
        _CPU_PREV.clear()
        _TELEMETRY_VERSION += 1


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


_INTERACTIVE_SHELLS = frozenset({
    'sh', 'bash', 'zsh', 'fish', 'dash', 'ksh', 'csh', 'tcsh', 'ash', 'nu', 'elvish', 'xonsh', 'pwsh',
})


def _ancestor_chain_to_root(fg_pid: int, spid: int, procs: dict[int, tuple[Any, ...]]) -> list[int]:
    """Return `[fg_pid, parent, ...]` walking up `ppid` toward (excluding) `spid`."""
    chain: list[int] = [fg_pid]
    seen = {fg_pid, spid}
    cur = fg_pid
    for _ in range(32):
        rec = procs.get(cur)
        if rec is None:
            break
        pp = int(rec[0])
        if pp <= 1 or pp in seen or pp not in procs:
            break
        chain.append(pp)
        seen.add(pp)
        cur = pp
    return chain


def _parse_ps_args_cmd(raw_args: str) -> tuple[str, list[str], str]:
    s = (raw_args or '').strip()
    if not s:
        return ('', [], '')
    try:
        argv = shlex.split(s)
    except ValueError:
        argv = s.split()
    comm = os.path.basename(argv[0].lstrip('-')) if argv else ''
    joined = ' '.join(shlex.quote(a) for a in argv) if argv else comm
    return (comm, argv, joined)


def _resolve_fg_cmds_from_procs(
    pairs: list[tuple[int, str]],
    procs: dict[int, tuple[int, int, int, str]],
    *,
    out_chains: dict[str, list[tuple[str, str]]] | None = None,
) -> tuple[dict[str, tuple[str, str]], dict[str, tuple[str, list[str]]]]:
    """Resolve foreground `(comm, args)` and `(comm, argv)` for each `(shell_pid, session)` pair."""
    session_cmds: dict[str, tuple[str, str]] = {}
    session_cmd_argvs: dict[str, tuple[str, list[str]]] = {}
    for spid, sess in pairs:
        sst = procs.get(spid)
        if sst is None:
            continue
        _ppid, spgrp, tpgid, sp_args = sst
        if tpgid <= 0 or tpgid == spgrp or tpgid == spid:
            s_comm, s_argv, s_joined = _parse_ps_args_cmd(sp_args)
            if s_comm and s_comm.lower() not in _INTERACTIVE_SHELLS:
                session_cmds[sess] = (s_comm, s_joined)
                if s_argv:
                    session_cmd_argvs[sess] = (s_comm, s_argv)
                if out_chains is not None:
                    out_chains[sess] = [(s_comm, s_joined)]
            else:
                session_cmds[sess] = ('', '')
            continue
        cands = [pid for pid, (_pp, pg, _tg, _a) in procs.items() if pg == tpgid and pid != spid]
        if not cands:
            session_cmds[sess] = ('', '')
            continue
        direct = [pid for pid in cands if procs[pid][0] == spid]
        if direct:
            fg_pid = min(direct)
        elif tpgid in cands:
            fg_pid = tpgid
        else:
            fg_pid = min(cands)
        comm, argv, joined = _parse_ps_args_cmd(procs[fg_pid][3])
        if comm or argv:
            session_cmds[sess] = (comm, joined)
            if argv:
                session_cmd_argvs[sess] = (comm, argv)
            if out_chains is not None:
                chain_cmds: list[tuple[str, str]] = []
                for cpid in _ancestor_chain_to_root(fg_pid, spid, procs):
                    cc, _ca, cj = _parse_ps_args_cmd(procs[cpid][3])
                    if cc or cj:
                        chain_cmds.append((cc, cj))
                if chain_cmds:
                    out_chains[sess] = chain_cmds
        else:
            session_cmds[sess] = ('', '')
    return (session_cmds, session_cmd_argvs)


def _read_linux_proc_cmd(pid: int) -> tuple[str, list[str], str]:
    comm = ''
    with suppress(OSError):
        with open(f'/proc/{pid}/comm', encoding='utf-8', errors='replace') as f:
            comm = f.read().strip()
    argv: list[str] = []
    with suppress(OSError):
        with open(f'/proc/{pid}/cmdline', 'rb') as f:
            raw_cmd = f.read()
        argv = [p.decode('utf-8', errors='replace') for p in raw_cmd.split(b'\x00') if p]
    if not comm and argv:
        comm = os.path.basename(argv[0].lstrip('-'))
    joined = ' '.join(shlex.quote(a) for a in argv) if argv else comm
    return (comm, argv, joined)


def _collect_local_zmx_cmds_linux(
    pairs: list[tuple[int, str]],
    *,
    out_chains: dict[str, list[tuple[str, str]]] | None = None,
) -> tuple[dict[str, tuple[str, str]], dict[str, tuple[str, list[str]]]]:
    """Collect local foreground commands from Linux `/proc` without spawning subprocesses."""
    procs: dict[int, tuple[int, int, int]] = {}
    try:
        names = os.listdir('/proc')
    except OSError:
        return ({}, {})
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f'/proc/{name}/stat', encoding='utf-8', errors='replace') as f:
                raw = f.read()
            rp = raw.rfind(')')
            if rp < 0:
                continue
            fields = raw[rp + 2:].split()
            if len(fields) < 6:
                continue
            procs[int(name)] = (int(fields[1]), int(fields[2]), int(fields[5]))
        except (OSError, ValueError):
            continue

    session_cmds: dict[str, tuple[str, str]] = {}
    session_cmd_argvs: dict[str, tuple[str, list[str]]] = {}
    for spid, sess in pairs:
        sst = procs.get(spid)
        if sst is None:
            continue
        _ppid, spgrp, tpgid = sst
        if tpgid <= 0 or tpgid == spgrp or tpgid == spid:
            s_comm, s_argv, s_joined = _read_linux_proc_cmd(spid)
            s_base = os.path.basename((s_argv[0] if s_argv else s_comm).lstrip('-')).lower()
            if s_comm and s_base not in _INTERACTIVE_SHELLS:
                session_cmds[sess] = (s_comm, s_joined)
                if s_argv:
                    session_cmd_argvs[sess] = (s_comm, s_argv)
                if out_chains is not None:
                    out_chains[sess] = [(s_comm, s_joined)]
            else:
                session_cmds[sess] = ('', '')
            continue
        cands = [pid for pid, (_pp, pg, _tg) in procs.items() if pg == tpgid and pid != spid]
        if not cands:
            session_cmds[sess] = ('', '')
            continue
        direct = [pid for pid in cands if procs[pid][0] == spid]
        if direct:
            fg_pid = min(direct)
        elif tpgid in cands:
            fg_pid = tpgid
        else:
            fg_pid = min(cands)
        comm, argv, joined = _read_linux_proc_cmd(fg_pid)
        if comm or argv:
            session_cmds[sess] = (comm, joined)
            if argv:
                session_cmd_argvs[sess] = (comm, argv)
            if out_chains is not None:
                chain_cmds: list[tuple[str, str]] = []
                for cpid in _ancestor_chain_to_root(fg_pid, spid, procs):
                    cc, _ca, cj = _read_linux_proc_cmd(cpid)
                    if cc or cj:
                        chain_cmds.append((cc, cj))
                if chain_cmds:
                    out_chains[sess] = chain_cmds
        else:
            session_cmds[sess] = ('', '')
    return (session_cmds, session_cmd_argvs)


def _collect_local_zmx_sessions(
    *,
    out_chains: dict[str, list[tuple[str, str]]] | None = None,
    probe_status: dict[str, bool] | None = None,
) -> tuple[
    dict[str, str],
    dict[str, tuple[str, str]],
    dict[str, tuple[str, list[str]]],
]:
    """Collect live CWDs and foreground commands for local `zmx` sessions (Linux + macOS)."""
    zmx_bin = zmx.find_local_zmx()
    if not zmx_bin:
        return ({}, {}, {})
    try:
        res = subprocess.run(
            [zmx_bin, 'list'],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=1.0,
            env=zmx.local_zmx_env(),
            check=False,
        )
    except Exception:
        if probe_status is not None:
            probe_status['cmd_ok'] = False
        return ({}, {}, {})
    if res.returncode != 0 or not res.stdout.strip():
        if probe_status is not None:
            probe_status['cmd_ok'] = (res.returncode == 0)
        return ({}, {}, {})
    detailed = zmx.parse_zmx_list_detailed(res.stdout)
    if not detailed:
        return ({}, {}, {})

    session_cwds: dict[str, str] = {}
    pairs: list[tuple[int, str]] = []
    for sess, info in detailed.items():
        kv = info.get('kv')
        if isinstance(kv, dict):
            fallback_cwd = _parse_zmx_cwd_value(kv.get('cwd'))
            if fallback_cwd:
                session_cwds[sess] = fallback_cwd
        pid = info.get('pid')
        if isinstance(pid, int) and pid > 0:
            pairs.append((pid, sess))

    if not pairs:
        return (session_cwds, {}, {})

    if sys.platform.startswith('linux'):
        for pid, sess in pairs:
            with suppress(OSError):
                d = os.readlink(f'/proc/{pid}/cwd')
                if d.startswith('/'):
                    session_cwds[sess] = d
        session_cmds, session_cmd_argvs = _collect_local_zmx_cmds_linux(pairs, out_chains=out_chains)
        return (session_cwds, session_cmds, session_cmd_argvs)

    lsof_bin = '/usr/sbin/lsof' if os.path.exists('/usr/sbin/lsof') else (shutil.which('lsof') or '')
    if lsof_bin:
        try:
            lres = subprocess.run(
                [lsof_bin, '-n', '-P', '-a', '-p', ','.join(str(p) for p, _ in pairs), '-d', 'cwd', '-Fn'],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=1.0,
                check=False,
            )
            if lres.stdout:
                pid_cwds = _parse_lsof_cwd_output(lres.stdout)
                for pid, sess in pairs:
                    if pid in pid_cwds:
                        session_cwds[sess] = pid_cwds[pid]
        except Exception:
            pass

    session_cmds: dict[str, tuple[str, str]] = {}
    session_cmd_argvs: dict[str, tuple[str, list[str]]] = {}
    ps_bin = '/bin/ps' if os.path.exists('/bin/ps') else (shutil.which('ps') or '')
    if ps_bin:
        try:
            pres = subprocess.run(
                [ps_bin, '-ax', '-o', 'pid=,ppid=,pgid=,tpgid=,args='],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=1.0,
                check=False,
            )
            if pres.returncode == 0 and pres.stdout:
                procs = _parse_ps_procs_output(pres.stdout)
                session_cmds, session_cmd_argvs = _resolve_fg_cmds_from_procs(
                    pairs, procs, out_chains=out_chains
                )
            elif probe_status is not None:
                probe_status['cmd_ok'] = False
        except Exception:
            if probe_status is not None:
                probe_status['cmd_ok'] = False

    return (session_cwds, session_cmds, session_cmd_argvs)


def _fetch_local_metrics() -> dict[str, Any]:
    """Collect local CPU %, RAM %, and Disk % (macOS + Linux)."""
    cpu_pct: int | None = None
    load1 = ''
    try:
        l1 = os.getloadavg()[0]
        load1 = f'{l1:.2f}'
    except OSError:
        pass

    ram_pct: int | None = None
    if sys.platform.startswith('linux'):
        try:
            with open('/proc/stat', encoding='utf-8') as f:
                first = f.readline().split()
            if len(first) >= 6 and first[0] == 'cpu':
                nums = [int(x) for x in first[1:]]
                total_j = sum(nums)
                idle_j = nums[3] + (nums[4] if len(nums) > 4 else 0)
                with _LOCK:
                    prev = _CPU_PREV.get(LOCAL_HOST_KEY)
                    _CPU_PREV[LOCAL_HOST_KEY] = (total_j, idle_j)
                if prev is not None:
                    dt = total_j - prev[0]
                    di = idle_j - prev[1]
                    if dt > 0:
                        cpu_pct = max(0, min(100, int(round(((dt - di) * 100) / dt))))
        except (OSError, ValueError):
            pass
        if cpu_pct is None and load1:
            try:
                ncpu = os.cpu_count() or 1
                cpu_pct = max(0, min(100, int(round((float(load1) / ncpu) * 100))))
            except ValueError:
                pass

        try:
            mem_total = 0
            mem_avail = 0
            with open('/proc/meminfo', encoding='utf-8') as f:
                for line in f:
                    if line.startswith('MemTotal:'):
                        mem_total = int(line.split()[1])
                    elif line.startswith('MemAvailable:'):
                        mem_avail = int(line.split()[1])
                    if mem_total and mem_avail:
                        break
            if mem_total > 0:
                ram_pct = max(0, min(100, int(round(((mem_total - mem_avail) * 100) / mem_total))))
        except (OSError, ValueError, IndexError):
            pass
    else:
        if load1:
            try:
                ncpu = os.cpu_count() or 1
                cpu_pct = max(0, min(100, int(round((float(load1) / ncpu) * 100))))
            except ValueError:
                pass

        try:
            try:
                total_bytes = os.sysconf('SC_PHYS_PAGES') * os.sysconf('SC_PAGE_SIZE')
            except (ValueError, OSError, AttributeError):
                mem_res = subprocess.run(
                    ['/usr/sbin/sysctl', '-n', 'hw.memsize'],
                    capture_output=True, text=True, timeout=1.0, check=False,
                )
                total_bytes = int(mem_res.stdout.strip()) if mem_res.returncode == 0 else 0
            vm_bin = '/usr/bin/vm_stat' if os.path.exists('/usr/bin/vm_stat') else 'vm_stat'
            vm_res = subprocess.run([vm_bin], capture_output=True, text=True, timeout=1.0, check=False)
            if total_bytes > 0 and vm_res.returncode == 0:
                page_size = 16384
                m_ps = re.search(r'page size of (\d+) bytes', vm_res.stdout)
                if m_ps:
                    page_size = int(m_ps.group(1))
                stats: dict[str, int] = {}
                for line in vm_res.stdout.splitlines():
                    if ':' in line:
                        k, v = line.split(':', 1)
                        digits = re.sub(r'[^0-9]', '', v)
                        if digits:
                            stats[k.strip()] = int(digits)
                active = stats.get('Pages active', 0)
                wired = stats.get('Pages wired down', 0)
                compressed = stats.get('Pages occupied by compressor', 0)
                used_bytes = (active + wired + compressed) * page_size
                ram_pct = max(0, min(100, int(round((used_bytes * 100) / total_bytes))))
        except Exception:
            pass

    disk_pct: int | None = None
    try:
        du = shutil.disk_usage('/')
        if du.total > 0:
            disk_pct = max(0, min(100, int(round((du.used * 100) / du.total))))
    except OSError:
        pass

    session_cmd_chains: dict[str, list[tuple[str, str]]] = {}
    probe_status: dict[str, bool] = {'cmd_ok': True}
    session_cwds, session_cmds, session_cmd_argvs = _collect_local_zmx_sessions(
        out_chains=session_cmd_chains,
        probe_status=probe_status,
    )

    return {
        'cpu_pct': cpu_pct,
        'ram_pct': ram_pct,
        'disk_pct': disk_pct,
        'load1': load1,
        'session_cwds': session_cwds,
        'session_cmds': session_cmds,
        'session_cmd_argvs': session_cmd_argvs,
        'session_cmd_chains': session_cmd_chains,
        '_zmx_cmd_ok': bool(probe_status.get('cmd_ok', True)),
        'updated_at': time.monotonic(),
        'ok': True,
    }


_SESS_FG_PY_B64 = base64.b64encode(
    (
        "import json, os, sys\n"
        "SHELLS = {'sh','bash','zsh','fish','dash','ksh','csh','tcsh','ash','nu','elvish','xonsh','pwsh'}\n"
        "def read_stat(pid):\n"
        "    try:\n"
        "        raw = open(f'/proc/{pid}/stat', encoding='utf-8', errors='replace').read()\n"
        "        rp = raw.rfind(')')\n"
        "        if rp < 0:\n"
        "            return None\n"
        "        f = raw[rp + 2:].split()\n"
        "        if len(f) < 6:\n"
        "            return None\n"
        "        return (int(f[1]), int(f[2]), int(f[5]))  # (ppid, pgrp, tpgid)\n"
        "    except Exception:\n"
        "        return None\n"
        "def read_argv(pid):\n"
        "    try:\n"
        "        b = open(f'/proc/{pid}/cmdline', 'rb').read()\n"
        "        parts = [p.decode('utf-8', errors='replace') for p in b.split(b'\\x00') if p]\n"
        "        return parts\n"
        "    except Exception:\n"
        "        return []\n"
        "def read_comm(pid):\n"
        "    try:\n"
        "        return open(f'/proc/{pid}/comm', encoding='utf-8', errors='replace').read().strip()\n"
        "    except Exception:\n"
        "        return ''\n"
        "pairs = []\n"
        "for raw in sys.argv[2:]:\n"
        "    for tok in raw.split():\n"
        "        if '=' in tok:\n"
        "            p, s = tok.split('=', 1)\n"
        "            if p.isdigit() and s:\n"
        "                pairs.append((int(p), s))\n"
        "if not pairs:\n"
        "    sys.exit(0)\n"
        "procs = {}\n"
        "for name in os.listdir('/proc'):\n"
        "    if name.isdigit():\n"
        "        st = read_stat(name)\n"
        "        if st is not None:\n"
        "            procs[int(name)] = st\n"
        "for spid, sess in pairs:\n"
        "    sst = procs.get(spid)\n"
        "    if sst is None:\n"
        "        continue\n"
        "    _ppid, spgrp, tpgid = sst\n"
        "    if tpgid <= 0 or tpgid == spgrp or tpgid == spid:\n"
        "        s_comm = read_comm(spid)\n"
        "        s_argv = read_argv(spid)\n"
        "        s_base = os.path.basename((s_argv[0] if s_argv else s_comm).lstrip('-')).lower()\n"
        "        if (s_comm or s_argv) and s_base not in SHELLS:\n"
        "            print('SESS_CMD_JSON ' + sess + ' ' + json.dumps({'comm': s_comm, 'argv': s_argv}, separators=(',', ':')))\n"
        "        else:\n"
        "            print('SESS_IDLE ' + sess)\n"
        "        continue\n"
        "    cands = [pid for pid, (pp, pg, _tg) in procs.items() if pg == tpgid and pid != spid]\n"
        "    if not cands:\n"
        "        print('SESS_IDLE ' + sess)\n"
        "        continue\n"
        "    direct = [pid for pid in cands if procs[pid][0] == spid]\n"
        "    if direct:\n"
        "        fg_pid = min(direct)\n"
        "    elif tpgid in cands:\n"
        "        fg_pid = tpgid\n"
        "    else:\n"
        "        fg_pid = min(cands)\n"
        "    comm = read_comm(fg_pid)\n"
        "    argv = read_argv(fg_pid)\n"
        "    chain = []\n"
        "    cur = fg_pid\n"
        "    seen = {fg_pid, spid}\n"
        "    for _ in range(32):\n"
        "        rec = procs.get(cur)\n"
        "        if rec is None:\n"
        "            break\n"
        "        pp = rec[0]\n"
        "        if pp <= 1 or pp in seen or pp not in procs:\n"
        "            break\n"
        "        seen.add(pp)\n"
        "        ac = read_comm(pp)\n"
        "        aa = read_argv(pp)\n"
        "        if ac or aa:\n"
        "            chain.append([ac, aa])\n"
        "        cur = pp\n"
        "    if comm or argv:\n"
        "        obj = {'comm': comm, 'argv': argv}\n"
        "        if chain:\n"
        "            obj['chain'] = chain\n"
        "        print('SESS_CMD_JSON ' + sess + ' ' + json.dumps(obj, separators=(',', ':')))\n"
        "    else:\n"
        "        print('SESS_IDLE ' + sess)\n"
    ).encode('utf-8')
).decode('ascii')


_WS_OWNERS_PY_B64 = base64.b64encode(
    (
        "import glob, json, os\n"
        "d = {}\n"
        "for p in glob.glob(os.path.expanduser('~/.local/state/kitty-mux/workspaces/*.json')):\n"
        "    try:\n"
        "        j = json.load(open(p, encoding='utf-8'))\n"
        "        d[j['id']] = {\n"
        "            'owner_client_id': j.get('owner_client_id', ''),\n"
        "            'owner_host': j.get('owner_host', ''),\n"
        "            'name': j.get('name', ''),\n"
        "            'generation': j.get('generation', 0),\n"
        "        }\n"
        "    except Exception:\n"
        "        pass\n"
        "print('WS_OWNERS ' + json.dumps(d, separators=(',', ':')))\n"
    ).encode('utf-8')
).decode('ascii')


def _build_metrics_probe_cmd() -> str:
    """Build the single-shot remote shell probe for CPU/RAM/Disk/OS/CWD/FG-cmd/WS-owners."""
    return (
        'sh -c \''
        'awk "NR==1 {t=0; for(i=2;i<=NF;i++) t+=\\$i; print \\"STAT \\" t \\" \\" (\\$5+\\$6)}" /proc/stat 2>/dev/null; '
        'awk "{print \\"LOAD \\" \\$1}" /proc/loadavg 2>/dev/null; '
        'nproc 2>/dev/null | awk "{print \\"NCPU \\" \\$1}"; '
        'awk "/^MemTotal:/{t=\\$2} /^MemAvailable:/{a=\\$2} END{if(t>0) printf \\"MEM %d\\\\n\\", int((t-a)*100/t)}" /proc/meminfo 2>/dev/null; '
        'df --output=pcent / 2>/dev/null | tail -n 1 | tr -dc "0-9" | awk "NF{print \\"DISK \\" \\$1}"; '
        'os_id=""; [ -r /etc/os-release ] && os_id=$(awk -F= "/^ID=/{gsub(/[^a-zA-Z0-9._-]/, \\"\\", \\$2); print tolower(\\$2); exit}" /etc/os-release 2>/dev/null); '
        '[ -z "$os_id" ] && os_id=$(uname -s 2>/dev/null | tr "[:upper:]" "[:lower:]"); '
        '[ -n "$os_id" ] && printf "OS %s\\n" "$os_id"; '
        'PATH="$HOME/.local/bin:/usr/local/bin:/opt/homebrew/bin:$PATH"; '
        'ZMX=$(command -v zmx 2>/dev/null || true); '
        'if [ -n "$ZMX" ]; then '
        '  zout=$("$ZMX" list 2>/dev/null); '
        '  pairs=""; pids=""; '
        '  while IFS= read -r line; do '
        '    s=""; p=""; '
        '    for tok in $line; do '
        '      case "$tok" in name=*|session_name=*) s="${tok#*=}" ;; pid=*) p="${tok#pid=}" ;; esac; '
        '    done; '
        '    [ -n "$s" ] && [ -n "$p" ] || continue; '
        '    d=$(readlink "/proc/$p/cwd" 2>/dev/null || true); '
        '    [ -n "$d" ] && printf "SESS_CWD %s %s %s\\n" "$p" "$s" "$d"; '
        '    pairs="${pairs}${p}=${s} "; pids="${pids:+${pids},}${p}"; '
        '  done <<EOF\n$zout\nEOF\n'
        '  if [ -n "$pairs" ]; then '
        f'    python3 -c "import base64,sys; exec(base64.b64decode(sys.argv[1]))" {_SESS_FG_PY_B64} "$pairs" 2>/dev/null || true; '
        '  fi; '
        'else '
        '  for p in /proc/[0-9]*; do '
        '    [ -O "$p/environ" ] || continue; '
        '    s=$(tr "\\0" "\\n" < "$p/environ" 2>/dev/null | sed -n "/^ZMX_SESSION=/{s///p;q;}"); '
        '    [ -n "$s" ] || continue; '
        '    d=$(readlink "$p/cwd" 2>/dev/null || true); '
        '    [ -n "$d" ] && printf "SESS_CWD %s %s %s\\n" "${p#/proc/}" "$s" "$d"; '
        '  done; '
        'fi; '
        'if [ -d "$HOME/.local/state/kitty-mux/workspaces" ]; then '
        f'  python3 -c "import base64,sys; exec(base64.b64decode(sys.argv[1]))" {_WS_OWNERS_PY_B64} 2>/dev/null || true; '
        'fi'
        '\''
    )


def _parse_host_metrics_output(host: str, stdout: str) -> dict[str, Any] | None:
    """Parse structured remote telemetry probe output into a normalized metrics dict (S-3)."""
    total_jiffies: int | None = None
    idle_jiffies: int | None = None
    load1 = ''
    ncpu = 1
    ram_pct: int | None = None
    disk_pct: int | None = None
    os_id: str | None = None
    sess_cwd_by_pid: dict[str, tuple[int, str]] = {}
    session_cmds: dict[str, tuple[str, str]] = {}
    session_cmd_argvs: dict[str, tuple[str, list[str]]] = {}
    session_cmd_chains: dict[str, list[tuple[str, str]]] = {}
    ws_owners: dict[str, dict[str, Any]] = {}

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        tag = parts[0]
        rest = parts[1] if len(parts) > 1 else ''
        if tag == 'STAT':
            nums = rest.split()
            if len(nums) >= 2:
                with suppress(ValueError):
                    total_jiffies = int(nums[0])
                    idle_jiffies = int(nums[1])
        elif tag == 'LOAD':
            load1 = rest.strip()
        elif tag == 'NCPU':
            with suppress(ValueError):
                ncpu = max(1, int(rest.strip()))
        elif tag == 'MEM':
            with suppress(ValueError):
                ram_pct = max(0, min(100, int(rest.strip())))
        elif tag == 'DISK':
            with suppress(ValueError):
                disk_pct = max(0, min(100, int(rest.strip())))
        elif tag == 'OS':
            os_id = rest.strip().lower() or None
        elif tag == 'SESS_CWD':
            sc_parts = rest.split(None, 2)
            if len(sc_parts) == 3:
                with suppress(ValueError):
                    sc_pid = int(sc_parts[0])
                    sc_sess = sc_parts[1].strip()
                    sc_dir = sc_parts[2].strip()
                    if sc_sess and sc_dir.startswith('/'):
                        prev_sc = sess_cwd_by_pid.get(sc_sess)
                        if prev_sc is None or sc_pid < prev_sc[0]:
                            sess_cwd_by_pid[sc_sess] = (sc_pid, sc_dir)
        elif tag == 'SESS_CMD_JSON':
            cm_parts = rest.split(None, 1)
            if len(cm_parts) == 2:
                cm_sess = cm_parts[0].strip()
                with suppress(Exception):
                    obj = json.loads(cm_parts[1])
                    if isinstance(obj, dict) and cm_sess:
                        cm_comm = str(obj.get('comm') or '').strip()
                        raw_argv = obj.get('argv')
                        argv_list = [str(a) for a in raw_argv if isinstance(a, str)] if isinstance(raw_argv, list) else []
                        if not cm_comm and argv_list:
                            cm_comm = os.path.basename(argv_list[0].lstrip('-'))
                        if cm_comm or argv_list:
                            joined = ' '.join(shlex.quote(a) for a in argv_list) if argv_list else cm_comm
                            session_cmds[cm_sess] = (cm_comm, joined)
                            if argv_list:
                                session_cmd_argvs[cm_sess] = (cm_comm, argv_list)
                            raw_chain = obj.get('chain')
                            if isinstance(raw_chain, list):
                                chain_list: list[tuple[str, str]] = [(cm_comm, joined)]
                                for item in raw_chain:
                                    if isinstance(item, (list, tuple)) and len(item) >= 2:
                                        ac = str(item[0] or '').strip()
                                        aa = [str(a) for a in item[1] if isinstance(a, str)] if isinstance(item[1], list) else []
                                        if not ac and aa:
                                            ac = os.path.basename(aa[0].lstrip('-'))
                                        aj = ' '.join(shlex.quote(a) for a in aa) if aa else ac
                                        if ac or aj:
                                            chain_list.append((ac, aj))
                                if len(chain_list) > 1:
                                    session_cmd_chains[cm_sess] = chain_list
        elif tag == 'SESS_IDLE':
            idle_sess = rest.strip()
            if idle_sess:
                session_cmds[idle_sess] = ('', '')
        elif tag == 'SESS_CMD':
            cm_parts = rest.split(None, 2)
            if len(cm_parts) >= 2:
                cm_sess = cm_parts[0].strip()
                cm_comm = cm_parts[1].strip()
                cm_args = cm_parts[2].strip() if len(cm_parts) > 2 else cm_comm
                if cm_sess and cm_comm:
                    session_cmds[cm_sess] = (cm_comm, cm_args)
        elif tag == 'WS_OWNERS':
            with suppress(Exception):
                parsed_ws = json.loads(rest.strip())
                if isinstance(parsed_ws, dict):
                    ws_owners = {
                        str(k): v
                        for k, v in parsed_ws.items()
                        if isinstance(k, str) and k and isinstance(v, dict)
                    }

    cpu_pct: int | None = None
    if total_jiffies is not None and idle_jiffies is not None:
        with _LOCK:
            prev = _CPU_PREV.get(host)
            _CPU_PREV[host] = (total_jiffies, idle_jiffies)
        if prev is not None:
            dt = total_jiffies - prev[0]
            di = idle_jiffies - prev[1]
            if dt > 0:
                cpu_pct = max(0, min(100, int(round(((dt - di) * 100) / dt))))
    if cpu_pct is None and load1:
        with suppress(ValueError):
            cpu_pct = max(0, min(100, int(round((float(load1) / ncpu) * 100))))

    if cpu_pct is None and ram_pct is None and disk_pct is None:
        return None

    session_cwds = {s: d for s, (_, d) in sess_cwd_by_pid.items()}
    if isinstance(ws_owners, dict):
        _ws_state.feed_ws_owners(host, ws_owners)
    return {
        'cpu_pct': cpu_pct,
        'ram_pct': ram_pct,
        'disk_pct': disk_pct,
        'load1': load1,
        'os_id': os_id,
        'session_cwds': session_cwds,
        'session_cmds': session_cmds,
        'session_cmd_argvs': session_cmd_argvs,
        'session_cmd_chains': session_cmd_chains,
        'ws_owners': ws_owners,
        'updated_at': time.monotonic(),
        'ok': True,
    }


def _fetch_host_metrics(host: str) -> dict[str, Any] | None:
    """Fetch CPU %, RAM %, Disk %, OS ID, session CWDs, and workspace owners over existing ControlMaster."""
    if not is_control_master_alive(host):
        return None
    try:
        argv = ssh_util.ssh_argv(
            host,
            _build_metrics_probe_cmd(),
            stdin_null=True,
            disable_tty=True,
            mux_only=True,
            batch_mode=True,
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
        if res.returncode != 0:
            return None
        return _parse_host_metrics_output(host, res.stdout)
    except Exception:
        return None


def _metrics_sig(m: dict[str, Any] | None) -> tuple[Any, ...] | None:
    if not isinstance(m, dict):
        return None
    sc = m.get('session_cwds')
    sc_sig = tuple(sorted((str(k), str(v)) for k, v in sc.items())) if isinstance(sc, dict) else ()
    # E-2: Include session_cmds so running -> SESS_IDLE transitions bump _TELEMETRY_VERSION.
    scmds = m.get('session_cmds')
    scmds_sig = (
        tuple(sorted((str(k), (str(v[0]), str(v[1])) if isinstance(v, (tuple, list)) and len(v) >= 2 else ('', '')) for k, v in scmds.items()))
        if isinstance(scmds, dict)
        else ()
    )
    wo = m.get('ws_owners')
    wo_sig = (
        tuple(
            sorted(
                (str(k), v.get('owner_client_id'), v.get('name'), v.get('generation'))
                for k, v in wo.items()
                if isinstance(v, dict)
            )
        )
        if isinstance(wo, dict)
        else ()
    )
    return (
        bool(m.get('ok', False)),
        m.get('cpu_pct'),
        m.get('ram_pct'),
        m.get('disk_pct'),
        m.get('os_id'),
        sc_sig,
        scmds_sig,
        wo_sig,
    )


def _apply_remote_host_result(host: str, metrics: dict[str, Any] | None) -> bool:
    """Commit one remote host's telemetry result under lock and bump version on change."""
    global _TELEMETRY_VERSION
    now = time.monotonic()
    host_changed = False
    with _LOCK:
        prev = _TELEMETRY.get(host)
        if metrics is not None:
            _TELEMETRY[host] = metrics
            if _metrics_sig(prev) != _metrics_sig(metrics):
                host_changed = True
        elif isinstance(prev, dict):
            # P1-3: Retain last-good metrics with ok=False on transient failure until TELEMETRY_STALE_AFTER.
            age = now - float(prev.get('updated_at') or 0.0)
            if age > TELEMETRY_STALE_AFTER:
                del _TELEMETRY[host]
                host_changed = True
            elif prev.get('ok', True):
                updated = dict(prev)
                updated['ok'] = False
                _TELEMETRY[host] = updated
                host_changed = True
        if host_changed:
            _TELEMETRY_VERSION += 1
    return host_changed


def _telemetry_poll_once(
    ev_stop: threading.Event | None = None,
    *,
    remote_timeout: float = REMOTE_POLL_WAIT_SECS,
) -> bool:
    """Run one poll cycle (local first, then remote hosts concurrently with bounded wait)."""
    global _TELEMETRY_VERSION
    stop = ev_stop or _STOP_EVENT
    local_changed = False

    try:
        local_metrics = _fetch_local_metrics()
    except Exception:
        local_metrics = None
    if stop.is_set():
        return False
    if isinstance(local_metrics, dict):
        with _LOCK:
            prev_local = _TELEMETRY.get(LOCAL_HOST_KEY)
            if isinstance(prev_local, dict):
                for k in ('cpu_pct', 'ram_pct', 'disk_pct'):
                    if local_metrics.get(k) is None and prev_local.get(k) is not None:
                        local_metrics[k] = prev_local[k]
                if not local_metrics.get('_zmx_cmd_ok', True):
                    for k in ('session_cmds', 'session_cmd_argvs', 'session_cmd_chains'):
                        if not local_metrics.get(k) and prev_local.get(k):
                            local_metrics[k] = prev_local[k]
            _TELEMETRY[LOCAL_HOST_KEY] = local_metrics
            if _metrics_sig(prev_local) != _metrics_sig(local_metrics):
                local_changed = True
                _TELEMETRY_VERSION += 1

    with _LOCK:
        hosts = sorted(_POLL_HOSTS)
        hosts_to_poll = [h for h in hosts if h not in _REMOTE_INFLIGHT]
        for h in hosts_to_poll:
            _REMOTE_INFLIGHT.add(h)

    remote_changed = False
    if hosts_to_poll and not stop.is_set():
        done_ev = threading.Event()
        remaining = [len(hosts_to_poll)]
        batch_lock = threading.Lock()
        batch_changed = [False]

        def _poll_one_remote(h: str) -> None:
            try:
                try:
                    metrics = _fetch_host_metrics(h)
                except Exception:
                    metrics = None
                if not stop.is_set():
                    if _apply_remote_host_result(h, metrics):
                        with batch_lock:
                            batch_changed[0] = True
            finally:
                with _LOCK:
                    _REMOTE_INFLIGHT.discard(h)
                with batch_lock:
                    remaining[0] -= 1
                    if remaining[0] <= 0:
                        done_ev.set()

        for h in hosts_to_poll:
            threading.Thread(
                target=_poll_one_remote,
                args=(h,),
                name=f'kitty-mux-telem-{h}',
                daemon=True,
            ).start()

        deadline = time.monotonic() + max(0.05, float(remote_timeout))
        while not done_ev.is_set() and not stop.is_set():
            wait_left = deadline - time.monotonic()
            if wait_left <= 0.0:
                break
            done_ev.wait(timeout=min(0.25, wait_left))

        with batch_lock:
            remote_changed = batch_changed[0]
    elif hosts_to_poll and stop.is_set():
        with _LOCK:
            for h in hosts_to_poll:
                _REMOTE_INFLIGHT.discard(h)

    return local_changed or remote_changed


def _telemetry_loop(stop_ev: threading.Event | None = None) -> None:
    """Daemon thread that polls local + active remote hosts without touching Kitty UI APIs."""
    ev_stop = stop_ev or _STOP_EVENT
    while not ev_stop.is_set():
        try:
            _telemetry_poll_once(ev_stop)
        except Exception as exc:
            # P1-3: Never allow an unexpected exception to kill the telemetry poller thread.
            with suppress(Exception):
                from kitty.utils import log_error
                log_error(f'kitty_mux.telemetry poll error: {exc}')

        _POLL_EVENT.wait(timeout=TELEMETRY_POLL_INTERVAL)
        _POLL_EVENT.clear()


SHPOOL_ATTACH_ALERT_GRACE_SECONDS = 8.0


def is_window_in_shpool_attach_grace(
    window: Any,
    grace_seconds: float = SHPOOL_ATTACH_ALERT_GRACE_SECONDS,
) -> bool:
    """Return True briefly after a shpool pane is created/resumed to suppress replayed alerts."""
    if window is None or getattr(window, 'destroyed', False):
        return False
    uv = getattr(window, 'user_vars', None) or {}
    if not (uv.get('shpool_session') or uv.get('shpool_ws_id')):
        return False
    created_ns = getattr(window, 'created_at', 0) or 0
    if created_ns <= 0:
        return False
    age_secs = (time.time_ns() - created_ns) / 1e9
    return 0.0 <= age_secs < grace_seconds


# --- Notification tracking (OSC 99 + user_vars) ---

def record_notification(window_id: int, title: str, body: str = '', kind: str = 'osc99') -> None:
    clean_title = ' '.join((title or '').split())[:48]
    clean_body = ' '.join((body or '').split())[:64]
    with _LOCK:
        _NOTIFICATIONS[window_id] = {
            'title': clean_title,
            'body': clean_body,
            'kind': kind,
            'ts': time.monotonic(),
        }


def clear_notification(window_id: int) -> bool:
    with _LOCK:
        return _NOTIFICATIONS.pop(window_id, None) is not None


def get_notification(window_id: int) -> dict[str, Any] | None:
    with _LOCK:
        item = _NOTIFICATIONS.get(window_id)
        return dict(item) if item else None


def get_all_notifications() -> dict[int, dict[str, Any]]:
    with _LOCK:
        return {wid: dict(val) for wid, val in _NOTIFICATIONS.items()}


def clear_tab_alerts(
    boss: Any,
    tab: Any,
    fallback_window: Any = None,
    from_draw: bool = False,
) -> bool:
    """Clear notifications, bells, done/error agent alerts, and desktop notifs for all panes in a tab."""
    windows = list(getattr(tab, 'windows', ()) or ()) if tab is not None else []
    if not windows and fallback_window is not None:
        windows = [fallback_window]
    if not windows:
        return False

    dirty = False
    borders_changed = False
    win_ids: set[int] = set()
    nm = getattr(boss, 'notification_manager', None) if boss is not None else None

    for w in windows:
        if w is None or getattr(w, 'destroyed', False):
            continue
        wid = getattr(w, 'id', None)
        if wid is not None:
            win_ids.add(wid)
            if clear_notification(wid):
                dirty = True
        if getattr(w, 'needs_attention', False):
            with suppress(Exception):
                w.needs_attention = False
                borders_changed = True
                dirty = True
        last_cmd_notif = getattr(w, 'last_cmd_end_notification', None)
        if last_cmd_notif is not None and nm is not None:
            with suppress(Exception):
                nm.close_notification(last_cmd_notif[0])
                w.last_cmd_end_notification = None
                dirty = True
        uv = getattr(w, 'user_vars', None)
        if isinstance(uv, dict) and uv.get('agent_status') in ('done', 'error'):
            if from_draw:
                uv['agent_status'] = 'idle'
            else:
                with suppress(Exception):
                    w.set_user_var('agent_status', 'idle')
            dirty = True

    if nm is not None and win_ids:
        in_prog = getattr(nm, 'in_progress_notification_commands', None)
        if in_prog:
            to_close = [
                (nid, cmd)
                for nid, cmd in list(in_prog.items())
                if getattr(cmd, 'channel_id', None) in win_ids
            ]
            for nid, cmd in to_close:
                with suppress(Exception):
                    nm.close_notification(nid)
                with suppress(Exception):
                    nm.purge_notification(cmd)
                dirty = True

    if borders_changed and not from_draw and tab is not None:
        with suppress(Exception):
            tab.relayout_borders()

    return dirty


# --- Remote context detection & shared agent status (F-5) ---

AGENT_STATUS_VALUES = frozenset({'running', 'idle', 'needs_input', 'done', 'error'})


def _is_local_agent_running(window: Any, agent_cmds: set[str]) -> bool:
    if window is None or getattr(window, 'destroyed', False) or not agent_cmds:
        return False
    child = getattr(window, 'child', None)
    if child is None:
        return False

    def _matches(argv: list[str] | tuple[str, ...] | None) -> bool:
        if not argv:
            return False
        base = os.path.basename(str(argv[0]))
        return base in agent_cmds

    for proc in getattr(child, 'foreground_processes', None) or ():
        if _matches(proc.get('cmdline')):
            return True
    return _matches(getattr(child, 'argv', None))


def _is_remote_agent_cmd(comm: str, args: str, agent_cmds: set[str]) -> bool:
    if not agent_cmds:
        return False
    c_base = os.path.basename((comm or '').strip())
    if c_base in agent_cmds:
        return True
    for tok in (args or '').split():
        base = os.path.basename(tok.rstrip('/'))
        if base in agent_cmds:
            return True
        if '=' in tok:
            val = tok.split('=', 1)[1].strip()
            if val in agent_cmds or os.path.basename(val.rstrip('/')) in agent_cmds:
                return True
        for ac in agent_cmds:
            if f'/{ac}/' in tok:
                return True
    return False


def effective_agent_status(window: Any) -> str:
    """Shared effective agent_status for both ``tab_bar.py`` and ``watcher.py`` (F-5).

    Uses live ``foreground_processes`` locally and ``telemetry``'s ``session_cmds``
    (with ``SESS_IDLE`` sentinel ``('', '')``) remotely so a dead agent never stays
    stuck in ``'running'`` suppressing OSC 99 notifications or bells.
    """
    if window is None or getattr(window, 'destroyed', False):
        return ''
    uv = getattr(window, 'user_vars', None) or {}
    st = (uv.get('agent_status') or '').strip()
    ctx = detect_remote_context(window)
    sb = (mux_config.load_config().get('statusbar') or {})
    agent_cmds = {str(c) for c in (sb.get('agent_commands') or ()) if c}
    sess = (ctx.get('session') or '').strip()
    if sess:
        metrics = get_host_telemetry(ctx['host'])
        scmds = metrics.get('session_cmds') if isinstance(metrics, dict) else None
        if isinstance(scmds, dict):
            if sess in scmds:
                rcmd = scmds[sess]
                if isinstance(rcmd, (tuple, list)) and len(rcmd) >= 2:
                    # SESS_IDLE ('', ''): foreground process is the shell itself -> no agent running
                    if not rcmd[0] and not rcmd[1]:
                        return ''
                    if agent_cmds:
                        if _is_remote_agent_cmd(str(rcmd[0]), str(rcmd[1]), agent_cmds):
                            return st if st in AGENT_STATUS_VALUES else 'idle'
                        schains = metrics.get('session_cmd_chains') if isinstance(metrics, dict) else None
                        if isinstance(schains, dict):
                            for c_comm, c_args in schains.get(sess) or ():
                                if _is_remote_agent_cmd(str(c_comm), str(c_args), agent_cmds):
                                    return st if st in AGENT_STATUS_VALUES else 'idle'
                        return ''
            elif is_local_host(ctx['host']) and scmds:
                # Telemetry for local zmx is active, but this newly opened session has not
                # been polled yet; don't fall back to inspecting Kitty's `zmx attach` wrapper.
                return st if st in AGENT_STATUS_VALUES else ''
    if not ctx['host'] or is_local_host(ctx['host']):
        if _is_local_agent_running(window, agent_cmds):
            return st if st in AGENT_STATUS_VALUES else 'idle'
        return ''
    return st if st in AGENT_STATUS_VALUES else ''


def detect_remote_context(window: Any) -> dict[str, str | None]:
    """Return `{'host': str|None, 'session': str|None, 'cwd': str|None}` for a Kitty Window."""
    if window is None or getattr(window, 'destroyed', False) or is_window_auto_hide_bar(window):
        return {'host': None, 'session': None, 'cwd': None}
    return remote_context.detect_remote_context(window)


def list_remote_sessions(host: str, timeout: float = 0.8) -> list[tuple[str, str]]:
    """Return `[(name, status), ...]` from local or remote `zmx list`."""
    return _ws_state.list_remote_sessions(host, timeout=timeout)


def reset_ssh_control_masters(
    hosts: set[str] | None = None,
    *,
    include_all_config_hosts: bool = False,
) -> list[str]:
    """Close active/stale SSH ControlMaster sockets for `hosts` (or all when requested)."""
    closed = ssh_util.reset_ssh_control_masters(
        hosts,
        include_all_config_hosts=include_all_config_hosts,
    )
    clear_telemetry_cache()
    _ws_state.clear_ws_owners_cache()
    return closed
