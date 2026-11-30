"""Async local/remote telemetry, notifications, tab-bar visibility, and remote context helpers."""

from __future__ import annotations

import base64
from contextlib import suppress
import glob
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
from typing import Any

from . import config as mux_config
from . import state as _ws_state

# Telemetry polling intervals (seconds)
TELEMETRY_POLL_INTERVAL = 4.0
TELEMETRY_STALE_AFTER = 45.0
LOCAL_HOST_KEY = '__local__'

SSH_BIN = (
    '/usr/local/bin/ssh'
    if (sys.platform == 'darwin' and os.path.exists('/usr/local/bin/ssh'))
    else (shutil.which('ssh') or 'ssh')
)

_LOCK = threading.Lock()
# key (host or LOCAL_HOST_KEY) -> {cpu_pct, ram_pct, disk_pct, load1, os_id, session_cwds, ws_owners, updated_at, ok}
_TELEMETRY: dict[str, dict[str, Any]] = {}
# host -> (prev_total, prev_idle) for exact Linux /proc/stat CPU% deltas
_CPU_PREV: dict[str, tuple[int, int]] = {}
_POLL_HOSTS: set[str] = set()
_TELEMETRY_VERSION = 0
_POLLER_STARTED = False
_POLL_EVENT = threading.Event()
_STOP_EVENT = threading.Event()


def stop_poller() -> None:
    """Signal any running telemetry poller thread in this module to exit cleanly."""
    global _POLLER_STARTED
    _STOP_EVENT.set()
    _POLL_EVENT.set()
    _POLLER_STARTED = False

# window_id -> {title, body, kind, ts}
_NOTIFICATIONS: dict[int, dict[str, Any]] = {}

# tab_id -> bool (True = force hidden, False = force shown; absent = auto)
_TAB_BAR_OVERRIDES: dict[int, bool] = {}

# Re-export workspace registry helpers from kitty_mux.state (single source of truth)
_OS_WINDOW_WORKSPACES = _ws_state._OS_WINDOW_WORKSPACES
OPEN_WORKSPACES_FILE = _ws_state.OPEN_WORKSPACES_FILE
LOCAL_HOST_ALIAS = _ws_state.LOCAL_HOST_ALIAS
is_local_host = _ws_state.is_local_host
register_os_window_workspace = _ws_state.register_os_window_workspace
get_os_window_workspace = _ws_state.get_os_window_workspace
get_workspace_for_window = _ws_state.get_workspace_for_window
get_workspaces_in_os_window = _ws_state.get_workspaces_in_os_window
window_session_name = _ws_state.window_session_name
all_workspaces = _ws_state.all_workspaces
all_os_window_workspaces = _ws_state.all_os_window_workspaces
find_workspace = _ws_state.find_workspace
find_os_window_for_workspace = _ws_state.find_os_window_for_workspace
get_or_assign_session_color = _ws_state.get_or_assign_session_color
set_session_color = _ws_state.set_session_color
SESSION_COLOR_POOL = _ws_state.SESSION_COLOR_POOL
update_os_window_workspace_name = _ws_state.update_os_window_workspace_name
allocate_next_pane_seq = _ws_state.allocate_next_pane_seq
mark_os_window_detached = _ws_state.mark_os_window_detached
set_os_window_detaching = _ws_state.set_os_window_detaching
mark_all_workspaces_detaching = _ws_state.mark_all_workspaces_detaching
unregister_os_window_workspace = _ws_state.unregister_os_window_workspace
save_open_workspaces_snapshot = _ws_state.save_open_workspaces_snapshot
load_open_workspaces_snapshot = _ws_state.load_open_workspaces_snapshot
clear_open_workspaces_snapshot = _ws_state.clear_open_workspaces_snapshot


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
    global _POLLER_STARTED
    with _LOCK:
        if not _POLLER_STARTED:
            _POLLER_STARTED = True
            t = threading.Thread(target=_telemetry_loop, name='kitty-mux-telemetry', daemon=True)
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


def is_control_master_alive(host: str) -> bool:
    """Pure local check against the existing SSH ControlMaster socket (zero network I/O)."""
    try:
        res = subprocess.run(
            [SSH_BIN, '-O', 'check', host],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=1.0,
            check=False,
        )
        return res.returncode == 0
    except Exception:
        return False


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

    return {
        'cpu_pct': cpu_pct,
        'ram_pct': ram_pct,
        'disk_pct': disk_pct,
        'load1': load1,
        'updated_at': time.monotonic(),
        'ok': True,
    }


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


def _fetch_host_metrics(host: str) -> dict[str, Any] | None:
    """Fetch CPU %, RAM %, Disk %, OS ID, session CWDs, and workspace owners over existing ControlMaster."""
    if not is_control_master_alive(host):
        return None
    remote_cmd = (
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
        '  if [ -n "$pids" ]; then '
        '    ps --ppid "$pids" -o ppid=,comm=,args= 2>/dev/null | awk -v pairs="$pairs" "'
        'BEGIN{n=split(pairs,a,\\" \\"); for(i=1;i<=n;i++){split(a[i],kv,\\"=\\"); if(kv[1]!=\\"\\") map[kv[1]]=kv[2]}} '
        '{pp=\\$1; if((pp in map) && !(pp in seen)){seen[pp]=1; s=map[pp]; \\$1=\\"\\"; sub(/^ +/,\\"\\"); print \\"SESS_CMD \\" s \\" \\" \\$0}}"; '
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
    try:
        res = subprocess.run(
            [
                SSH_BIN,
                '-n',
                '-T',
                '-o', 'ControlMaster=no',
                '-o', 'BatchMode=yes',
                '-o', 'ConnectTimeout=2',
                host,
                remote_cmd,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if res.returncode != 0:
            return None

        total_jiffies: int | None = None
        idle_jiffies: int | None = None
        load1 = ''
        ncpu = 1
        ram_pct: int | None = None
        disk_pct: int | None = None
        os_id: str | None = None
        sess_cwd_by_pid: dict[str, tuple[int, str]] = {}
        session_cmds: dict[str, tuple[str, str]] = {}
        ws_owners: dict[str, dict[str, Any]] = {}

        for raw_line in res.stdout.splitlines():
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
                        ws_owners = parsed_ws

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
            'ws_owners': ws_owners,
            'updated_at': time.monotonic(),
            'ok': True,
        }
    except Exception:
        return None


def _metrics_sig(m: dict[str, Any] | None) -> tuple[Any, ...] | None:
    if not m:
        return None
    sc = m.get('session_cwds')
    sc_sig = tuple(sorted(sc.items())) if isinstance(sc, dict) else ()
    wo = m.get('ws_owners')
    wo_sig = (
        tuple(sorted((k, v.get('owner_client_id'), v.get('name'), v.get('generation')) for k, v in wo.items()))
        if isinstance(wo, dict)
        else ()
    )
    return (
        m.get('cpu_pct'),
        m.get('ram_pct'),
        m.get('disk_pct'),
        m.get('os_id'),
        sc_sig,
        wo_sig,
    )


def _telemetry_loop(stop_ev: threading.Event | None = None) -> None:
    """Daemon thread that polls local + active remote hosts without touching Kitty UI APIs."""
    global _TELEMETRY_VERSION
    ev_stop = stop_ev or _STOP_EVENT
    while not ev_stop.is_set():
        changed = False

        local_metrics = _fetch_local_metrics()
        if ev_stop.is_set():
            break
        with _LOCK:
            prev_local = _TELEMETRY.get(LOCAL_HOST_KEY)
            if prev_local:
                for k in ('cpu_pct', 'ram_pct', 'disk_pct'):
                    if local_metrics.get(k) is None and prev_local.get(k) is not None:
                        local_metrics[k] = prev_local[k]
            _TELEMETRY[LOCAL_HOST_KEY] = local_metrics
            if _metrics_sig(prev_local) != _metrics_sig(local_metrics):
                changed = True

        with _LOCK:
            hosts = sorted(_POLL_HOSTS)
        for host in hosts:
            if ev_stop.is_set():
                break
            metrics = _fetch_host_metrics(host)
            with _LOCK:
                prev = _TELEMETRY.get(host)
                if metrics is not None:
                    _TELEMETRY[host] = metrics
                    if _metrics_sig(prev) != _metrics_sig(metrics):
                        changed = True
                elif host in _TELEMETRY:
                    del _TELEMETRY[host]
                    changed = True

        if changed:
            with _LOCK:
                _TELEMETRY_VERSION += 1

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


# --- Remote context detection ---

def _extract_ssh_host_from_cmdline(cmdline: list[str] | tuple[str, ...] | None) -> tuple[str | None, str | None]:
    """Parse (host, session) from an ssh / kitten ssh / kmux / sp command line."""
    if not cmdline:
        return (None, None)
    args = [str(a) for a in cmdline]
    base0 = os.path.basename(args[0]) if args else ''

    if base0 in ('kmux', 'sp'):
        reserved = {'ls', 'list', 'kill', 'rm', 'detach', 'status', 'reset'}
        pos: list[str] = []
        i = 1
        while i < len(args):
            tok = args[i]
            if tok in ('-d', '--dir') and i + 1 < len(args):
                i += 2
                continue
            if tok.startswith('--dir='):
                i += 1
                continue
            if tok.startswith('-'):
                i += 1
                continue
            pos.append(tok)
            i += 1
        if len(pos) < 2 or pos[0] in reserved:
            return (None, None)
        host = pos[0].split('@', 1)[-1]
        sub = pos[1]
        if sub in reserved:
            return (None, None)
        if sub in ('attach', 'a'):
            return (host, pos[2]) if len(pos) >= 3 else (None, None)
        if sub == 'new':
            return (host, pos[2] if len(pos) >= 3 else None)
        return (host, sub)

    shpool_idx = -1
    if base0 == 'shpool_ssh.py' or (base0 == 'ssh.py' and ('kitty_mux' in args[0] or 'kitty_shpool' in args[0])):
        shpool_idx = 1
    elif base0.startswith('python') and len(args) >= 2:
        b1 = os.path.basename(args[1])
        if b1 == 'shpool_ssh.py' or (b1 == 'ssh.py' and ('kitty_mux' in args[1] or 'kitty_shpool' in args[1])):
            shpool_idx = 2
    if shpool_idx > 0:
        host = None
        session = None
        i = shpool_idx
        while i < len(args):
            tok = args[i]
            if tok in ('-s', '--session') and i + 1 < len(args):
                session = args[i + 1]
                i += 2
                continue
            if tok.startswith('--session='):
                session = tok.split('=', 1)[1]
                i += 1
                continue
            if tok in ('-d', '--dir', '--connect-timeout', '--ws-id', '--client-id') and i + 1 < len(args):
                i += 2
                continue
            if tok.startswith('-'):
                i += 1
                continue
            host = tok.split('@', 1)[-1]
            break
        return (host, session or ('main' if host else None))

    idx = -1
    if base0 == 'ssh':
        idx = 1
    elif base0 in ('kitten', 'kitty'):
        for j, tok in enumerate(args[1:], start=1):
            if tok == 'ssh':
                idx = j + 1
                break
    if idx < 0:
        return (None, None)

    session = None
    host = None
    skip_next = False
    value_flags = {
        '-b', '-c', '-D', '-E', '-e', '-F', '-I', '-i', '-J', '-L', '-l',
        '-m', '-O', '-o', '-p', '-Q', '-R', '-S', '-W', '-w', '--kitten',
    }
    i = idx
    while i < len(args):
        tok = args[i]
        if skip_next:
            skip_next = False
            i += 1
            continue
        if tok == '--kitten' and i + 1 < len(args):
            kv = args[i + 1]
            if kv.startswith('env=SHPOOL_SESSION='):
                session = kv.split('=', 2)[2]
            i += 2
            continue
        if tok.startswith('--kitten='):
            kv = tok.split('=', 1)[1]
            if kv.startswith('env=SHPOOL_SESSION='):
                session = kv.split('=', 2)[2]
            i += 1
            continue
        if tok in value_flags:
            skip_next = True
            i += 1
            continue
        if tok.startswith('-'):
            i += 1
            continue
        host = tok.split('@', 1)[-1]
        break
    return (host, session)


def detect_remote_context(window: Any) -> dict[str, str | None]:
    """Return {'host': str|None, 'session': str|None, 'cwd': str|None} for a Kitty Window."""
    if window is None or getattr(window, 'destroyed', False) or is_window_auto_hide_bar(window):
        return {'host': None, 'session': None, 'cwd': None}

    uv = getattr(window, 'user_vars', None) or {}
    host = uv.get('shpool_host') or None
    session = uv.get('shpool_session') or None
    cwd = uv.get('remote_cwd') or None

    if not host:
        child = getattr(window, 'child', None)
        if child is not None:
            fg = getattr(child, 'foreground_processes', None) or []
            for proc in fg:
                p_host, p_sess = _extract_ssh_host_from_cmdline(proc.get('cmdline'))
                if p_host:
                    host = p_host
                    if not session and p_sess:
                        session = p_sess
                    break
            if not host:
                p_host, p_sess = _extract_ssh_host_from_cmdline(getattr(child, 'argv', None))
                if p_host:
                    host = p_host
                    if not session and p_sess:
                        session = p_sess

    if host and not cwd:
        reported = getattr(window, 'last_reported_cwd', None)
        if not reported:
            child = getattr(window, 'child', None)
            if child is not None:
                reported = getattr(child, 'last_reported_cwd', None)
        if isinstance(reported, str) and reported.startswith('/'):
            cwd = reported

    ws_meta = get_workspace_for_window(window)
    if ws_meta and is_local_host(ws_meta.get('host')):
        host = LOCAL_HOST_ALIAS

    return {'host': host, 'session': session, 'cwd': cwd}


def list_remote_sessions(host: str, timeout: float = 0.8) -> list[tuple[str, str]]:
    """Return [(name, status), ...] from local or remote `zmx list`."""
    return _ws_state.list_remote_sessions(host, timeout=timeout)


def kill_remote_sessions(host: str, sessions: list[str], timeout: float = 4.0) -> tuple[bool, str]:
    """Kill one or more remote `shpool` sessions over SSH."""
    clean = [s.strip() for s in sessions if s and s.strip()]
    if not host or not clean:
        return (True, '')
    quoted = ' '.join(shlex.quote(s) for s in clean)
    try:
        res = subprocess.run(
            [
                SSH_BIN,
                '-n',
                '-T',
                '-o', 'BatchMode=yes',
                '-o', 'ConnectTimeout=3',
                host,
                'sh -c \'export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"; '
                'for b in "$(command -v shpool 2>/dev/null)" "$HOME/.local/bin/shpool" "$HOME/.cargo/bin/shpool" /usr/local/bin/shpool /usr/bin/shpool; do '
                '[ -x "$b" ] && exec "$b" kill "$@"; done; echo "shpool not found" >&2; exit 127\' _ ' + quoted,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except Exception as err:
        return (False, str(err))
    if res.returncode == 0:
        return (True, '')
    err = (res.stderr or res.stdout or '').strip()
    if 'not found' in err.lower() and 'shpool not found' not in err.lower():
        return (True, '')
    return (False, err or f'ssh exited {res.returncode}')


def _parse_ssh_config_hosts(path: str, hosts: set[str], visited: set[str]) -> None:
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
                        _parse_ssh_config_hosts(matched, hosts, visited)
        elif key == 'host':
            for h in parts[1:]:
                h = h.strip('"').strip("'")
                if h and '*' not in h and '?' not in h and not h.startswith('!'):
                    hosts.add(h)


def _ssh_config_hosts() -> set[str]:
    hosts: set[str] = set()
    _parse_ssh_config_hosts(os.path.expanduser('~/.ssh/config'), hosts, set())
    return hosts


def reset_ssh_control_masters(hosts: set[str] | None = None) -> list[str]:
    """Close active/stale SSH ControlMaster sockets cleanly."""
    targets = set(hosts or ()) | _ssh_config_hosts()
    closed: list[str] = []
    for host in sorted(targets):
        if not host:
            continue
        try:
            res = subprocess.run(
                [SSH_BIN, '-O', 'exit', host],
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

    ssh_dir = os.path.expanduser('~/.ssh')
    try:
        for entry in os.listdir(ssh_dir):
            if entry.startswith('cm-'):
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
                        closed.append(entry)
    except OSError:
        pass
    clear_telemetry_cache()
    return closed
