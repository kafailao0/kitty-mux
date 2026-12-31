"""Async local/remote telemetry, notifications, tab-bar visibility, and remote context helpers."""

from __future__ import annotations

import base64
from contextlib import suppress
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.parse

from . import config as mux_config
from . import kmux_ctl
from . import paths
from . import registry
from . import remote_context
from . import ssh_util
from . import state as _ws_state
from . import var_schema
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
# Volatile stats: key (host or LOCAL_HOST_KEY) -> {cpu_pct, ram_pct, disk_pct, load1, os_id, session_cwds, ws_owners, updated_at, ok}
# Expires after TELEMETRY_STALE_AFTER (45s) so sysstat pills dim/clear on disconnect.
_TELEMETRY: dict[str, dict[str, Any]] = {}
# Per-host mux_bridge tunnel latency snapshots: host -> {last_rtt_ms, p50_ms, p90_ms, max_ms, baseline_ms, missed_pings, ping_timeout_ms, health, state, updated_at}
_TUNNEL_LATENCY: dict[str, dict[str, Any]] = {}
# Sticky metadata: key (host or LOCAL_HOST_KEY) -> {'os_id': str|None, 'session_cwds': dict[str, str], 'updated_at': float}
# Updated on every successful poll and survives transient SSH disconnects (>45s) so distro icons
# and tab CWD labels never flicker during Wi-Fi drops or sleep/wake.
_STICKY_HOST_META: dict[str, dict[str, Any]] = {}
# host -> (prev_total, prev_idle) for exact Linux /proc/stat CPU% deltas
_CPU_PREV: dict[str, tuple[int, int]] = {}
# host -> monotonic timestamp of last remote kmux-ctl.sock self-heal attempt
_CTL_HEAL_LAST_TS: dict[str, float] = {}
CTL_SOCK_HEAL_COOLDOWN_SECS = 15.0
_POLL_HOSTS: set[str] = set()
_REMOTE_INFLIGHT: set[str] = set()
_TELEMETRY_VERSION = 0
_POLLER_STARTED = False
_POLLER_THREAD: threading.Thread | None = None
_POLL_EVENT = threading.Event()
_STOP_EVENT = threading.Event()

# window_id -> {title, body, kind, ts}
_NOTIFICATIONS: dict[int, dict[str, Any]] = {}

# window_id -> monotonic timestamp of last zmx attach/reconnect (P1-7)
_ATTACH_GRACE_TS: dict[int, float] = {}
_ACTIVE_GRACE_WIDS: set[int] = set()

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


def is_window_auto_hide_bar(window: Any) -> bool:
    """Return True if this window explicitly opted into `hide_tab_bar` (e.g. floating `os-panel` popups)."""
    if window is None or getattr(window, 'destroyed', False):
        return False
    uv = getattr(window, 'user_vars', None) or {}
    return uv.get('hide_tab_bar') in ('1', 'true', 'yes')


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


def _host_cache_key(host: str | None) -> str:
    clean = (host or '').strip()
    return clean if (clean and not is_local_host(clean)) else LOCAL_HOST_KEY


def _update_sticky_host_meta_locked(key: str, metrics: dict[str, Any]) -> None:
    """Update sticky per-host metadata (`os_id`, `session_cwds`, `host_cfg_toml`) from a successful poll.

    Caller MUST hold `_LOCK`. Sticky metadata survives volatile telemetry expiry (>45s).
    """
    prev = _STICKY_HOST_META.get(key)
    os_id = prev.get('os_id') if isinstance(prev, dict) else None
    raw_os = metrics.get('os_id')
    if isinstance(raw_os, str) and raw_os.strip():
        os_id = raw_os.strip().lower()

    prev_cwds = (
        dict(prev['session_cwds'])
        if (isinstance(prev, dict) and isinstance(prev.get('session_cwds'), dict))
        else {}
    )
    raw_cwds = metrics.get('session_cwds')
    zmx_ok = bool(metrics.get('_zmx_cmd_ok', True))
    if isinstance(raw_cwds, dict) and zmx_ok:
        clean_cwds: dict[str, str] = {}
        for raw_s, raw_d in raw_cwds.items():
            s = (str(raw_s) if raw_s is not None else '').strip()
            d = remote_context.sanitize_cwd(raw_d)
            if s and d:
                clean_cwds[s] = d
        # Intentional heuristic: if a poll returns an empty session_cwds map (e.g. a remote
        # probe where `zmx list` transiently returned empty without a separate `_zmx_cmd_ok`
        # flag), retain prior sticky CWDs until the next non-empty poll or OSC `remote_cwd`.
        session_cwds = clean_cwds if clean_cwds else prev_cwds
    else:
        session_cwds = prev_cwds

    host_cfg_toml: str | None = prev.get('host_cfg_toml') if isinstance(prev, dict) else None
    if isinstance(metrics.get('host_cfg_toml'), str):
        host_cfg_toml = metrics['host_cfg_toml']
        if key != LOCAL_HOST_KEY:
            mux_config.update_remote_host_config(key, host_cfg_toml)
    elif metrics.get('host_cfg_absent'):
        host_cfg_toml = None
        if key != LOCAL_HOST_KEY:
            mux_config.update_remote_host_config(key, None)

    if os_id or session_cwds or host_cfg_toml is not None:
        _STICKY_HOST_META[key] = {
            'os_id': os_id,
            'session_cwds': session_cwds,
            'host_cfg_toml': host_cfg_toml,
            'updated_at': float(metrics.get('updated_at') or time.monotonic()),
        }


def get_host_telemetry(host: str | None) -> dict[str, Any] | None:
    key = _host_cache_key(host)
    now = time.monotonic()
    with _LOCK:
        entry = _TELEMETRY.get(key)
        if not entry:
            return None
        if now - entry.get('updated_at', 0.0) > TELEMETRY_STALE_AFTER:
            return None
        return dict(entry)


def _latency_display_sig(info: dict[str, Any] | None, *, show_ok: bool) -> Any:
    if not isinstance(info, dict):
        return None
    state = str(info.get('state') or 'connected')
    health = str(info.get('health') or 'unknown')
    if health in ('ok', 'unknown') and not show_ok:
        return (state, health)
    return (
        state,
        health,
        info.get('p50_ms'),
        info.get('p90_ms'),
        info.get('last_rtt_ms'),
        int(info.get('missed_pings') or 0),
    )


def get_host_tunnel_latency(host: str | None) -> dict[str, Any] | None:
    """Return fresh cached `mux_bridge` tunnel latency snapshot for a remote `host` (or None)."""
    clean = (host or '').strip()
    if not clean or is_local_host(clean):
        return None
    now = time.monotonic()
    with _LOCK:
        entry = _TUNNEL_LATENCY.get(clean)
        if not entry:
            return None
        if now - float(entry.get('updated_at') or 0.0) > TELEMETRY_STALE_AFTER:
            return None
        return dict(entry)


def update_host_tunnel_latency(host: str, info: dict[str, Any] | None) -> bool:
    """Commit one remote host's tunnel latency snapshot under lock; bump version on visible change."""
    global _TELEMETRY_VERSION
    clean = (host or '').strip()
    if not clean or is_local_host(clean):
        return False
    show_ok = mux_config.ssh_latency_mode() == 'always'
    changed = False
    with _LOCK:
        prev = _TUNNEL_LATENCY.get(clean)
        if info is None:
            if clean in _TUNNEL_LATENCY:
                del _TUNNEL_LATENCY[clean]
                if _latency_display_sig(prev, show_ok=show_ok) is not None:
                    changed = True
        else:
            stored = dict(info)
            stored.setdefault('state', 'connected')
            stored['updated_at'] = float(stored.get('updated_at') or time.monotonic())
            _TUNNEL_LATENCY[clean] = stored
            if _latency_display_sig(prev, show_ok=show_ok) != _latency_display_sig(stored, show_ok=show_ok):
                changed = True
        if changed:
            _TELEMETRY_VERSION += 1
    return changed


def get_sticky_host_meta(host: str | None) -> dict[str, Any] | None:
    """Return sticky per-host metadata (`os_id`, `session_cwds`) that survives volatile expiry."""
    key = _host_cache_key(host)
    with _LOCK:
        entry = _STICKY_HOST_META.get(key)
        if isinstance(entry, dict):
            return {
                'os_id': entry.get('os_id'),
                'session_cwds': dict(entry.get('session_cwds') or {}),
                'updated_at': float(entry.get('updated_at') or 0.0),
            }
        # Fallback if a caller/test seeded `_TELEMETRY` directly without going through poll commit.
        vol = _TELEMETRY.get(key)
        if isinstance(vol, dict):
            raw_os = vol.get('os_id')
            os_id = raw_os.strip().lower() if isinstance(raw_os, str) and raw_os.strip() else None
            raw_cwds = vol.get('session_cwds')
            cwds = dict(raw_cwds) if isinstance(raw_cwds, dict) else {}
            if os_id or cwds:
                return {
                    'os_id': os_id,
                    'session_cwds': cwds,
                    'updated_at': float(vol.get('updated_at') or 0.0),
                }
        return None


def get_cached_os_id(host: str | None) -> str:
    """Return cached lowercase OS ID for `host` (fresh telemetry first, then sticky metadata)."""
    metrics = get_host_telemetry(host)
    if isinstance(metrics, dict):
        os_id = (metrics.get('os_id') or '').strip().lower()
        if os_id:
            return os_id
    sticky = get_sticky_host_meta(host)
    if isinstance(sticky, dict):
        os_id = (sticky.get('os_id') or '').strip().lower()
        if os_id:
            return os_id
    return ''


def get_fresh_session_cwd(host: str | None, session: str | None) -> str | None:
    """Return sanitized CWD ONLY from fresh (`ok=True`) live telemetry, never sticky fallback."""
    sess = (session or '').strip()
    if not sess:
        return None
    metrics = get_host_telemetry(host)
    if not isinstance(metrics, dict) or not metrics.get('ok', True):
        return None
    scwds = metrics.get('session_cwds')
    if not isinstance(scwds, dict):
        return None
    return remote_context.sanitize_cwd(scwds.get(sess))


def note_session_cwd(host: str | None, session: str | None, cwd: str | None) -> bool:
    """Update sticky session CWD from a pane-reported `remote_cwd` change (e.g. shell OSC 1337).

    Keeps sticky metadata synchronized with live shell CWD changes when telemetry polling
    is failing while the pane's own SSH session remains active.
    """
    sess = (session or '').strip()
    clean_cwd = remote_context.sanitize_cwd(cwd)
    if not sess or not clean_cwd:
        return False
    key = _host_cache_key(host)
    now = time.monotonic()
    with _LOCK:
        prev = _STICKY_HOST_META.get(key)
        if isinstance(prev, dict):
            prev_cwds = dict(prev.get('session_cwds') or {})
            if prev_cwds.get(sess) == clean_cwd:
                return False
            prev_cwds[sess] = clean_cwd
            _STICKY_HOST_META[key] = {
                'os_id': prev.get('os_id'),
                'session_cwds': prev_cwds,
                'updated_at': now,
            }
        else:
            vol = _TELEMETRY.get(key)
            os_id = None
            if isinstance(vol, dict):
                raw_os = vol.get('os_id')
                if isinstance(raw_os, str) and raw_os.strip():
                    os_id = raw_os.strip().lower()
            _STICKY_HOST_META[key] = {
                'os_id': os_id,
                'session_cwds': {sess: clean_cwd},
                'updated_at': now,
            }
        return True


def get_cached_session_cwds(host: str | None) -> dict[str, str]:
    """Return cached `{session: cwd}` map for `host` (fresh telemetry first, then sticky metadata)."""
    metrics = get_host_telemetry(host)
    if isinstance(metrics, dict) and metrics.get('ok', True) and isinstance(metrics.get('session_cwds'), dict):
        scwds = metrics['session_cwds']
        if scwds:
            return dict(scwds)
        if metrics.get('_zmx_cmd_ok', True):
            return {}
    sticky = get_sticky_host_meta(host)
    if isinstance(sticky, dict) and isinstance(sticky.get('session_cwds'), dict):
        return dict(sticky['session_cwds'])
    if isinstance(metrics, dict) and isinstance(metrics.get('session_cwds'), dict):
        return dict(metrics['session_cwds'])
    return {}


def get_cached_session_cwd(host: str | None, session: str | None) -> str | None:
    """Return sanitized cached CWD for `(host, session)` (fresh telemetry first, then sticky metadata)."""
    sess = (session or '').strip()
    if not sess:
        return None
    scwds = get_cached_session_cwds(host)
    return remote_context.sanitize_cwd(scwds.get(sess))


def export_reload_state() -> dict[str, Any]:
    """Snapshot in-memory telemetry, sticky host metadata, and alerts for `reload_config`."""
    with _LOCK:
        return {
            'poll_hosts': set(_POLL_HOSTS),
            'notifications': {k: dict(v) for k, v in _NOTIFICATIONS.items()},
            'tab_bar_overrides': dict(_TAB_BAR_OVERRIDES),
            'telemetry': {k: dict(v) for k, v in _TELEMETRY.items()},
            'tunnel_latency': {k: dict(v) for k, v in _TUNNEL_LATENCY.items()},
            'sticky_host_meta': {
                k: {
                    'os_id': v.get('os_id'),
                    'session_cwds': dict(v.get('session_cwds') or {}),
                    'host_cfg_toml': v.get('host_cfg_toml'),
                    'updated_at': float(v.get('updated_at') or 0.0),
                }
                for k, v in _STICKY_HOST_META.items()
                if isinstance(v, dict)
            },
            'cpu_prev': dict(_CPU_PREV),
            'attach_grace_ts': dict(_ATTACH_GRACE_TS),
            'active_grace_wids': set(_ACTIVE_GRACE_WIDS),
            'version': int(_TELEMETRY_VERSION),
        }


def import_reload_state(state: dict[str, Any] | None) -> set[str]:
    """Restore snapshot from `export_reload_state()` after reload; returns saved poll hosts."""
    global _TELEMETRY_VERSION
    if not isinstance(state, dict):
        return set()
    saved_hosts = set(state.get('poll_hosts') or ())
    with _LOCK:
        notifs = state.get('notifications')
        if isinstance(notifs, dict):
            _NOTIFICATIONS.update({k: dict(v) for k, v in notifs.items() if isinstance(v, dict)})
        overrides = state.get('tab_bar_overrides')
        if isinstance(overrides, dict):
            _TAB_BAR_OVERRIDES.update(overrides)
        metrics = state.get('telemetry')
        if isinstance(metrics, dict):
            _TELEMETRY.update({k: dict(v) for k, v in metrics.items() if isinstance(v, dict)})
        tlat = state.get('tunnel_latency')
        if isinstance(tlat, dict):
            _TUNNEL_LATENCY.update({k: dict(v) for k, v in tlat.items() if isinstance(v, dict)})
        sticky = state.get('sticky_host_meta')
        if isinstance(sticky, dict):
            for k, v in sticky.items():
                if isinstance(v, dict):
                    hcfg = v.get('host_cfg_toml') if isinstance(v.get('host_cfg_toml'), str) else None
                    _STICKY_HOST_META[k] = {
                        'os_id': v.get('os_id'),
                        'session_cwds': dict(v.get('session_cwds') or {}),
                        'host_cfg_toml': hcfg,
                        'updated_at': float(v.get('updated_at') or 0.0),
                    }
                    if hcfg is not None and k != LOCAL_HOST_KEY:
                        mux_config.update_remote_host_config(k, hcfg)
        cpu_prev = state.get('cpu_prev')
        if isinstance(cpu_prev, dict):
            _CPU_PREV.update(cpu_prev)
        attach_ts = state.get('attach_grace_ts')
        if isinstance(attach_ts, dict):
            _ATTACH_GRACE_TS.update(attach_ts)
        active_grace = state.get('active_grace_wids')
        if isinstance(active_grace, (set, list, tuple)):
            _ACTIVE_GRACE_WIDS.update(active_grace)
        saved_ver = int(state.get('version') or 0)
        _TELEMETRY_VERSION = saved_ver + 1
    return saved_hosts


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


def clear_telemetry_cache(*, clear_sticky: bool = True, hosts: set[str] | None = None) -> None:
    global _TELEMETRY_VERSION
    with _LOCK:
        if hosts is None:
            _TELEMETRY.clear()
            _TUNNEL_LATENCY.clear()
            _CPU_PREV.clear()
            if clear_sticky:
                _STICKY_HOST_META.clear()
        else:
            for raw_h in hosts:
                h = (raw_h or '').strip()
                if not h:
                    continue
                _TELEMETRY.pop(h, None)
                _TUNNEL_LATENCY.pop(h, None)
                _CPU_PREV.pop(h, None)
                if clear_sticky:
                    _STICKY_HOST_META.pop(h, None)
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
    out_pids: dict[str, tuple[int, int]] | None = None,
) -> tuple[dict[str, tuple[str, str]], dict[str, tuple[str, list[str]]]]:
    """Resolve foreground `(comm, args)` and `(comm, argv)` for each `(shell_pid, session)` pair."""
    session_cmds: dict[str, tuple[str, str]] = {}
    session_cmd_argvs: dict[str, tuple[str, list[str]]] = {}
    for spid, sess in pairs:
        sst = procs.get(spid)
        if sst is None:
            continue
        sppid, spgrp, tpgid, sp_args = sst
        if tpgid <= 0 or tpgid == spgrp or tpgid == spid:
            s_comm, s_argv, s_joined = _parse_ps_args_cmd(sp_args)
            if s_comm and s_comm.lower() not in _INTERACTIVE_SHELLS:
                session_cmds[sess] = (s_comm, s_joined)
                if s_argv:
                    session_cmd_argvs[sess] = (s_comm, s_argv)
                if out_chains is not None:
                    out_chains[sess] = [(s_comm, s_joined)]
                if out_pids is not None:
                    out_pids[sess] = (spid, sppid if sppid > 1 else 0)
                continue
            if tpgid <= 0:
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
            if out_pids is not None:
                out_pids[sess] = (fg_pid, spid)
        else:
            session_cmds[sess] = ('', '')
    return (session_cmds, session_cmd_argvs)


_MACOS_LIBC: Any = None


def _parse_nul_environ_bytes(raw: bytes, patterns: tuple[str, ...] | list[str]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for entry in raw.split(b'\x00'):
        if b'=' not in entry:
            continue
        kb, vb = entry.split(b'=', 1)
        try:
            k = kb.decode('ascii')
        except UnicodeDecodeError:
            continue
        v = vb.decode('utf-8', errors='replace')
        parsed[k] = v
    return mux_config.sanitize_env_map(parsed, patterns=patterns)


def _diff_proc_env(
    fg_env: dict[str, str],
    base_env: dict[str, str] | None,
    *,
    require_base: bool,
) -> dict[str, str]:
    if not fg_env:
        return {}
    if base_env is None:
        return {} if require_base else dict(fg_env)
    return {k: v for k, v in fg_env.items() if base_env.get(k) != v}


def _read_linux_proc_env(pid: int, patterns: tuple[str, ...]) -> dict[str, str] | None:
    try:
        with open(f'/proc/{pid}/environ', 'rb') as f:
            raw = f.read()
    except OSError:
        return None
    return _parse_nul_environ_bytes(raw, patterns)


def _read_macos_proc_env(pid: int, patterns: tuple[str, ...]) -> dict[str, str] | None:
    """Read own-UID process environment on macOS via `sysctl` `KERN_PROCARGS2` (lossless, no subprocess)."""
    global _MACOS_LIBC
    import ctypes
    import ctypes.util
    import struct

    if _MACOS_LIBC is None:
        lib_path = ctypes.util.find_library('c') or '/usr/lib/libSystem.B.dylib'
        _MACOS_LIBC = ctypes.CDLL(lib_path)
    libc = _MACOS_LIBC
    mib = (ctypes.c_int * 3)(1, 49, int(pid))  # CTL_KERN, KERN_PROCARGS2
    size = ctypes.c_size_t(0)
    if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or size.value <= 4:
        return None
    buf = ctypes.create_string_buffer(size.value)
    if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0 or size.value <= 4:
        return None
    data = buf.raw[: size.value]
    argc = struct.unpack_from('i', data, 0)[0]
    if argc < 0:
        return None
    pos = data.find(b'\x00', 4)
    if pos < 0:
        return {}
    while pos < len(data) and data[pos] == 0:
        pos += 1
    for _ in range(argc):
        nul = data.find(b'\x00', pos)
        if nul < 0:
            return {}
        pos = nul + 1
    if pos >= len(data) or data[pos] == 0:
        return {}
    end = data.find(b'\x00\x00', pos)
    env_bytes = data[pos:end] if end >= 0 else data[pos:]
    return _parse_nul_environ_bytes(env_bytes, patterns)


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
    out_envs: dict[str, dict[str, str]] | None = None,
    env_patterns: tuple[str, ...] = (),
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
    want_env = out_envs is not None and bool(env_patterns)
    for spid, sess in pairs:
        sst = procs.get(spid)
        if sst is None:
            continue
        sppid, spgrp, tpgid = sst
        if tpgid <= 0 or tpgid == spgrp or tpgid == spid:
            s_comm, s_argv, s_joined = _read_linux_proc_cmd(spid)
            s_base = os.path.basename((s_argv[0] if s_argv else s_comm).lstrip('-')).lower()
            if s_comm and s_base not in _INTERACTIVE_SHELLS:
                session_cmds[sess] = (s_comm, s_joined)
                if s_argv:
                    session_cmd_argvs[sess] = (s_comm, s_argv)
                if out_chains is not None:
                    out_chains[sess] = [(s_comm, s_joined)]
                if want_env:
                    fg_env = _read_linux_proc_env(spid, env_patterns)
                    if fg_env:
                        base_env = _read_linux_proc_env(sppid, env_patterns) if sppid > 1 else None
                        diff = _diff_proc_env(fg_env, base_env, require_base=False)
                        if diff and out_envs is not None:
                            out_envs[sess] = diff
                continue
            if tpgid <= 0:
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
            if want_env:
                fg_env = _read_linux_proc_env(fg_pid, env_patterns)
                if fg_env:
                    base_env = _read_linux_proc_env(spid, env_patterns)
                    diff = _diff_proc_env(fg_env, base_env, require_base=True)
                    if diff and out_envs is not None:
                        out_envs[sess] = diff
        else:
            session_cmds[sess] = ('', '')
    return (session_cmds, session_cmd_argvs)


def _collect_local_zmx_sessions(
    *,
    out_chains: dict[str, list[tuple[str, str]]] | None = None,
    out_envs: dict[str, dict[str, str]] | None = None,
    env_patterns: tuple[str, ...] = (),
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
        fuse_mounts: tuple[str, ...] | None = None
        for pid, sess in pairs:
            with suppress(OSError):
                d = os.readlink(f'/proc/{pid}/cwd')
                if d.startswith('/'):
                    if not os.path.isdir(d) and not d.endswith(' (deleted)'):
                        if fuse_mounts is None:
                            fuse_mounts = remote_context.read_fuse_mountpoints()
                        d = remote_context.resolve_detached_fuse_cwd(d, fuse_mounts=fuse_mounts)
                    session_cwds[sess] = d
        session_cmds, session_cmd_argvs = _collect_local_zmx_cmds_linux(
            pairs, out_chains=out_chains, out_envs=out_envs, env_patterns=env_patterns
        )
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
                fg_pids: dict[str, tuple[int, int]] = {}
                session_cmds, session_cmd_argvs = _resolve_fg_cmds_from_procs(
                    pairs,
                    procs,
                    out_chains=out_chains,
                    out_pids=fg_pids if (out_envs is not None and env_patterns and sys.platform == 'darwin') else None,
                )
                if out_envs is not None and env_patterns and sys.platform == 'darwin' and fg_pids:
                    with suppress(Exception):
                        for sess, (fg_pid, base_pid) in fg_pids.items():
                            fg_env = _read_macos_proc_env(fg_pid, env_patterns)
                            if not fg_env:
                                continue
                            # SIP strips envp from platform shells like /bin/zsh (returning {});
                            # only diff when base_pid exposes matching env vars or non-empty env.
                            base_env = _read_macos_proc_env(base_pid, env_patterns) if base_pid > 1 else None
                            diff = _diff_proc_env(fg_env, base_env, require_base=False)
                            if diff:
                                out_envs[sess] = diff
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
    session_cmd_envs: dict[str, dict[str, str]] = {}
    env_pats = mux_config.get_resurrect_preserve_env()
    probe_status: dict[str, bool] = {'cmd_ok': True}
    session_cwds, session_cmds, session_cmd_argvs = _collect_local_zmx_sessions(
        out_chains=session_cmd_chains,
        out_envs=session_cmd_envs if env_pats else None,
        env_patterns=env_pats,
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
        'session_cmd_envs': session_cmd_envs,
        '_zmx_cmd_ok': bool(probe_status.get('cmd_ok', True)),
        'updated_at': time.monotonic(),
        'ok': True,
    }


_SESS_FG_PY_B64 = base64.b64encode(
    (
        "import base64, fnmatch, json, os, re, sys\n"
        "SHELLS = {'sh','bash','zsh','fish','dash','ksh','csh','tcsh','ash','nu','elvish','xonsh','pwsh'}\n"
        "ENV_RE = re.compile(r'\\A[A-Za-z_][A-Za-z0-9_]{0,127}\\Z')\n"
        "def has_ctl(s):\n"
        "    for ch in s:\n"
        "        o = ord(ch)\n"
        "        if o < 0x20 or (0x7F <= o <= 0x9F) or (0xD800 <= o <= 0xDFFF) or ch in ('\\u2028', '\\u2029'):\n"
        "            return True\n"
        "    return False\n"
        "def read_env(pid, pats):\n"
        "    try:\n"
        "        b = open(f'/proc/{pid}/environ', 'rb').read()\n"
        "    except Exception:\n"
        "        return None\n"
        "    out = {}\n"
        "    for ent in b.split(b'\\x00'):\n"
        "        if b'=' not in ent:\n"
        "            continue\n"
        "        kb, vb = ent.split(b'=', 1)\n"
        "        try:\n"
        "            k = kb.decode('ascii')\n"
        "        except Exception:\n"
        "            continue\n"
        "        if not ENV_RE.match(k) or not any(fnmatch.fnmatchcase(k, p) for p in pats):\n"
        "            continue\n"
        "        v = vb.decode('utf-8', errors='replace')\n"
        "        if len(v) <= 512 and not has_ctl(v):\n"
        "            out[k] = v\n"
        "    return out\n"
        "def diff_env(fg_pid, base_pid, pats, require_base):\n"
        "    if not pats:\n"
        "        return {}\n"
        "    fe = read_env(fg_pid, pats)\n"
        "    if not fe:\n"
        "        return {}\n"
        "    be = read_env(base_pid, pats) if base_pid > 1 else None\n"
        "    if be is None:\n"
        "        return {} if require_base else dict(sorted(fe.items())[:16])\n"
        "    return dict(sorted((k, v) for k, v in fe.items() if be.get(k) != v)[:16])\n"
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
        "args = sys.argv[2:]\n"
        "env_pats = []\n"
        "if len(args) >= 2 and args[0] == '--env-b64':\n"
        "    try:\n"
        "        rp = json.loads(base64.b64decode(args[1]).decode('utf-8'))\n"
        "        if isinstance(rp, list):\n"
        "            env_pats = [p for p in rp if isinstance(p, str) and p][:32]\n"
        "    except Exception:\n"
        "        pass\n"
        "    args = args[2:]\n"
        "pairs = []\n"
        "for raw in args:\n"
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
        "    sppid, spgrp, tpgid = sst\n"
        "    if tpgid <= 0 or tpgid == spgrp or tpgid == spid:\n"
        "        s_comm = read_comm(spid)\n"
        "        s_argv = read_argv(spid)\n"
        "        s_base = os.path.basename((s_argv[0] if s_argv else s_comm).lstrip('-')).lower()\n"
        "        if (s_comm or s_argv) and s_base not in SHELLS:\n"
        "            sobj = {'comm': s_comm, 'argv': s_argv}\n"
        "            senv = diff_env(spid, sppid, env_pats, False)\n"
        "            if senv:\n"
        "                sobj['env'] = senv\n"
        "            print('SESS_CMD_JSON ' + sess + ' ' + json.dumps(sobj, separators=(',', ':')))\n"
        "            continue\n"
        "        if tpgid <= 0:\n"
        "            print('SESS_IDLE ' + sess)\n"
        "            continue\n"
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
        "        fenv = diff_env(fg_pid, spid, env_pats, True)\n"
        "        if fenv:\n"
        "            obj['env'] = fenv\n"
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


def _build_metrics_probe_cmd(env_patterns: tuple[str, ...] | list[str] = ()) -> str:
    """Build the single-shot remote shell probe for CPU/RAM/Disk/OS/CWD/FG-cmd/WS-owners."""
    env_flag = ''
    if env_patterns:
        pats_b64 = base64.b64encode(
            json.dumps(list(env_patterns), separators=(',', ':')).encode('utf-8')
        ).decode('ascii')
        env_flag = f'--env-b64 {pats_b64} '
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
        + remote_context.REMOTE_FIX_DETACHED_CWD_SH
        + 'ZMX=$(command -v zmx 2>/dev/null || true); '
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
        '    if [ -n "$d" ]; then _fix_cwd "$d"; d="$_rcwd"; printf "SESS_CWD %s %s %s\\n" "$p" "$s" "$d"; fi; '
        '    pairs="${pairs}${p}=${s} "; pids="${pids:+${pids},}${p}"; '
        '  done <<EOF\n$zout\nEOF\n'
        '  if [ -n "$pairs" ]; then '
        f'    python3 -c "import base64,sys; exec(base64.b64decode(sys.argv[1]))" {_SESS_FG_PY_B64} {env_flag}"$pairs" 2>/dev/null || true; '
        '  fi; '
        'else '
        '  for p in /proc/[0-9]*; do '
        '    [ -O "$p/environ" ] || continue; '
        '    s=$(tr "\\0" "\\n" < "$p/environ" 2>/dev/null | sed -n "/^ZMX_SESSION=/{s///p;q;}"); '
        '    [ -n "$s" ] || continue; '
        '    d=$(readlink "$p/cwd" 2>/dev/null || true); '
        '    if [ -n "$d" ]; then _fix_cwd "$d"; d="$_rcwd"; printf "SESS_CWD %s %s %s\\n" "${p#/proc/}" "$s" "$d"; fi; '
        '  done; '
        'fi; '
        'if [ -d "$HOME/.local/state/kitty-mux/workspaces" ]; then '
        f'  python3 -c "import base64,sys; exec(base64.b64decode(sys.argv[1]))" {_WS_OWNERS_PY_B64} 2>/dev/null || true; '
        'fi; '
        '_hcfg="${XDG_CONFIG_HOME:-$HOME/.config}/kitty-mux/host.toml"; '
        'if [ -r "$_hcfg" ]; then '
        '  _hsz=$(wc -c < "$_hcfg" 2>/dev/null | tr -dc "0-9"); '
        '  if [ -n "$_hsz" ] && [ "$_hsz" -le 32768 ]; then '
        '    _hb64=$(base64 < "$_hcfg" 2>/dev/null | tr -d "\\r\\n"); '
        '    [ -n "$_hb64" ] && printf "HOST_CFG_B64 %s\\n" "$_hb64"; '
        '  fi; '
        'else '
        '  printf "HOST_CFG_ABSENT 1\\n"; '
        'fi; '
        '_rdir="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"; '
        'if [ -S "$HOME/.local/state/kitty-mux/ctl/kmux-ctl.sock" ] && { [ ! -d "$_rdir" ] || [ ! -w "$_rdir" ] || [ -S "$_rdir/kmux-ctl.sock" ]; }; then '
        '  printf "CTL_SOCK 1\\n"; '
        'else '
        '  printf "CTL_SOCK 0\\n"; '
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
    ctl_sock_ok: bool | None = None
    host_cfg_toml: str | None = None
    host_cfg_absent = False
    sess_cwd_by_pid: dict[str, tuple[int, str]] = {}
    session_cmds: dict[str, tuple[str, str]] = {}
    session_cmd_argvs: dict[str, tuple[str, list[str]]] = {}
    session_cmd_chains: dict[str, list[tuple[str, str]]] = {}
    session_cmd_envs: dict[str, dict[str, str]] = {}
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
                            raw_env = obj.get('env')
                            if isinstance(raw_env, dict):
                                clean_env = mux_config.sanitize_env_map(raw_env)
                                if clean_env:
                                    session_cmd_envs[cm_sess] = clean_env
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
        elif tag == 'CTL_SOCK':
            raw_cs = rest.strip()
            if raw_cs in ('0', '1'):
                ctl_sock_ok = (raw_cs == '1')
        elif tag == 'HOST_CFG_B64':
            raw_b64 = rest.strip()
            if raw_b64:
                with suppress(Exception):
                    decoded_bytes = base64.b64decode(raw_b64, validate=True)
                    if len(decoded_bytes) <= mux_config.MAX_REMOTE_HOST_CONFIG_BYTES:
                        host_cfg_toml = decoded_bytes.decode('utf-8')
                        host_cfg_absent = False
        elif tag == 'HOST_CFG_ABSENT':
            if host_cfg_toml is None:
                host_cfg_absent = True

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
    out_metrics: dict[str, Any] = {
        'cpu_pct': cpu_pct,
        'ram_pct': ram_pct,
        'disk_pct': disk_pct,
        'load1': load1,
        'os_id': os_id,
        'session_cwds': session_cwds,
        'session_cmds': session_cmds,
        'session_cmd_argvs': session_cmd_argvs,
        'session_cmd_chains': session_cmd_chains,
        'session_cmd_envs': session_cmd_envs,
        'ws_owners': ws_owners,
        'updated_at': time.monotonic(),
        'ok': True,
    }
    if ctl_sock_ok is not None:
        out_metrics['ctl_sock_ok'] = ctl_sock_ok
    if host_cfg_toml is not None:
        out_metrics['host_cfg_toml'] = host_cfg_toml
    elif host_cfg_absent:
        out_metrics['host_cfg_absent'] = True
    return out_metrics


def _is_valid_ctl_dir(path: str) -> bool:
    p = (path or '').strip()
    if not p or not p.startswith('/') or len(p) > 78:
        return False
    if ':' in p or any(ch.isspace() or ord(ch) < 32 for ch in p):
        return False
    return '..' not in p.split('/')


def _resolve_remote_ctl_dir_mux_only(host: str) -> str:
    stamp = os.path.join(paths.state_dir(), f'ctl-dir-{paths.safe_host_slug(host)}.ok')
    with suppress(OSError):
        with open(stamp, encoding='utf-8') as f:
            cached = f.read().strip()
        if _is_valid_ctl_dir(cached):
            return cached
    probe = (
        'CTL_DIR="$HOME/.local/state/kitty-mux/ctl"; '
        'if [ "${#CTL_DIR}" -gt 72 ] && [ -n "${XDG_RUNTIME_DIR:-}" ] && [ -d "$XDG_RUNTIME_DIR" ]; then '
        'CTL_DIR="$XDG_RUNTIME_DIR/kitty-mux-ctl"; fi; '
        'mkdir -m 700 -p "$CTL_DIR" "$HOME/.local/state/kitty-mux/ctl" 2>/dev/null || true; '
        'printf "%s\\n" "$CTL_DIR"'
    )
    try:
        res = ssh_util.run_remote_cmd(
            host,
            f'sh -c {shlex.quote(probe)}',
            timeout=3.0,
            mux_only=True,
            batch_mode=True,
            connect_timeout=2,
        )
        if res.returncode == 0:
            lines = [ln.strip() for ln in (res.stdout or '').splitlines() if ln.strip()]
            cand = lines[-1] if lines else ''
            if _is_valid_ctl_dir(cand):
                return cand
    except Exception:
        pass
    return ''


def _maybe_heal_remote_ctl_sock(host: str, *, now: float | None = None) -> bool:
    """Self-heal missing/dangling remote `kmux-ctl.sock` over an existing live ControlMaster."""
    if not host or is_local_host(host) or not ssh_util.is_valid_host(host):
        return False
    kpid = os.getpid()
    local_sock = paths.ctl_sock_path(host, kpid)
    if not os.path.exists(local_sock):
        return False
    t_now = time.monotonic() if now is None else float(now)
    with _LOCK:
        last = _CTL_HEAL_LAST_TS.get(host)
        if last is not None and (t_now - last) < CTL_SOCK_HEAL_COOLDOWN_SECS:
            return False
        _CTL_HEAL_LAST_TS[host] = t_now
    if not is_control_master_alive(host):
        return False
    remote_ctl_dir = _resolve_remote_ctl_dir_mux_only(host)
    if not remote_ctl_dir:
        return False
    remote_abs = f'{remote_ctl_dir.rstrip("/")}/kmux-ctl-{kpid}-{secrets.token_hex(6)}.sock'
    try:
        fwd_argv = [
            ssh_util.get_ssh_bin(),
            '-O', 'forward',
            '-R', f'{remote_abs}:{local_sock}',
            '--',
            ssh_util.validate_host(host),
        ]
        fwd = subprocess.run(
            fwd_argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if fwd.returncode != 0:
            return False
        q_abs = shlex.quote(remote_abs)
        q_dir = shlex.quote(remote_ctl_dir)
        link_script = (
            f'CTL_DIR={q_dir}; HOME_CTL_DIR="$HOME/.local/state/kitty-mux/ctl"; '
            'RUN_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"; '
            'mkdir -m 700 -p "$CTL_DIR" "$HOME_CTL_DIR" 2>/dev/null || true; '
            f'if [ -S {q_abs} ]; then '
            f'chmod 600 {q_abs} 2>/dev/null || true; '
            f'ln -sfn {q_abs} "$CTL_DIR/kmux-ctl.sock" 2>/dev/null || true; '
            f'[ "$CTL_DIR" = "$HOME_CTL_DIR" ] || ln -sfn {q_abs} "$HOME_CTL_DIR/kmux-ctl.sock" 2>/dev/null || true; '
            f'if [ -n "$RUN_DIR" ] && [ -d "$RUN_DIR" ] && [ -w "$RUN_DIR" ]; then '
            f'ln -sfn {q_abs} "$RUN_DIR/kmux-ctl.sock" 2>/dev/null || true; fi; '
            'exit 0; fi; exit 1'
        )
        lnk_argv = ssh_util.ssh_argv(
            host,
            f'sh -c {shlex.quote(link_script)}',
            stdin_null=True,
            disable_tty=True,
            mux_only=True,
            batch_mode=True,
            connect_timeout=2,
        )
        lnk = subprocess.run(
            lnk_argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        return lnk.returncode == 0
    except Exception:
        return False


def _fetch_host_metrics(host: str) -> dict[str, Any] | None:
    """Fetch CPU %, RAM %, Disk %, OS ID, session CWDs, and workspace owners.

    Uses the active `mux_bridge` native Rust `metrics` RPC when connected (zero SSH
    or remote Python spawns), falling back transparently to the SSH ControlMaster probe.
    """
    from . import mux_bridge

    env_pats = mux_config.get_resurrect_preserve_env()
    rpc_params: dict[str, Any] = {'env_patterns': list(env_pats)} if env_pats else {}
    ok_rpc, res_rpc, err_rpc = mux_bridge.rpc_call(
        host,
        'metrics',
        rpc_params,
        timeout=3.0,
        require_cached_tunnel=True,
    )
    if ok_rpc and isinstance(res_rpc, dict) and isinstance(res_rpc.get('raw_lines'), str):
        return _parse_host_metrics_output(host, res_rpc['raw_lines'])
    if not ok_rpc and err_rpc and err_rpc not in mux_bridge.RPC_FALLBACK_ERRORS:
        return None

    if not is_control_master_alive(host):
        return None
    try:
        argv = ssh_util.ssh_argv(
            host,
            _build_metrics_probe_cmd(env_patterns=env_pats),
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
        metrics = _parse_host_metrics_output(host, res.stdout)
        if isinstance(metrics, dict) and metrics.get('ctl_sock_ok') is False:
            with suppress(Exception):
                if _maybe_heal_remote_ctl_sock(host):
                    metrics['ctl_sock_ok'] = True
        return metrics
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
    senvs = m.get('session_cmd_envs')
    senvs_sig = (
        tuple(
            sorted(
                (str(k), tuple(sorted((str(ek), str(ev)) for ek, ev in v.items())))
                for k, v in senvs.items()
                if isinstance(v, dict)
            )
        )
        if isinstance(senvs, dict)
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
        senvs_sig,
        wo_sig,
    )


def _apply_remote_host_result(host: str, metrics: dict[str, Any] | None) -> bool:
    """Commit one remote host's telemetry result under lock and bump version on change."""
    global _TELEMETRY_VERSION
    now = time.monotonic()
    host_changed = False
    key = _host_cache_key(host)
    with _LOCK:
        prev = _TELEMETRY.get(key)
        if metrics is not None:
            _TELEMETRY[key] = metrics
            _update_sticky_host_meta_locked(key, metrics)
            if _metrics_sig(prev) != _metrics_sig(metrics):
                host_changed = True
        elif isinstance(prev, dict):
            # Capture sticky os_id/session_cwds before volatile metrics expire or dim.
            if key not in _STICKY_HOST_META:
                _update_sticky_host_meta_locked(key, prev)
            # P1-3: Retain last-good metrics with ok=False on transient failure until TELEMETRY_STALE_AFTER.
            age = now - float(prev.get('updated_at') or 0.0)
            if age > TELEMETRY_STALE_AFTER:
                del _TELEMETRY[key]
                host_changed = True
            elif prev.get('ok', True):
                updated = dict(prev)
                updated['ok'] = False
                _TELEMETRY[key] = updated
                host_changed = True
        if host_changed:
            _TELEMETRY_VERSION += 1
    return host_changed


def _poll_bridge_tunnel_latencies(hosts: list[str]) -> bool:
    """Refresh per-host SSH tunnel latency from local `mux_bridge` in one Unix-socket call."""
    if not hosts:
        return False
    try:
        from . import mux_bridge
        data = mux_bridge.query_bridge_status(timeout=0.5)
    except Exception:
        return False
    if not isinstance(data, dict):
        changed = False
        for h in hosts:
            if update_host_tunnel_latency(h, None):
                changed = True
        return changed
    by_host: dict[str, dict[str, Any]] = {}
    for item in data.get('tunnels') or ():
        if isinstance(item, dict) and item.get('host'):
            by_host[str(item['host'])] = item
    now = time.monotonic()
    changed = False
    for h in hosts:
        t = by_host.get(h)
        if not t or str(t.get('state') or '') != 'connected':
            if update_host_tunnel_latency(h, None):
                changed = True
            continue
        raw_lat = t.get('latency')
        if isinstance(raw_lat, dict):
            snap = dict(raw_lat)
        else:
            rtt = t.get('last_rtt_ms')
            snap = {
                'last_rtt_ms': rtt,
                'p50_ms': rtt,
                'p90_ms': rtt,
                'max_ms': rtt,
                'baseline_ms': rtt,
                'sample_count': 1 if rtt is not None else 0,
                'missed_pings': 0,
                'ping_timeout_ms': 0,
                'health': 'ok' if rtt is not None else 'unknown',
            }
        snap['state'] = 'connected'
        snap['updated_at'] = now
        if update_host_tunnel_latency(h, snap):
            changed = True
    return changed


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
                    for k in ('session_cwds', 'session_cmds', 'session_cmd_argvs', 'session_cmd_chains', 'session_cmd_envs'):
                        if not local_metrics.get(k) and prev_local.get(k):
                            local_metrics[k] = prev_local[k]
            _TELEMETRY[LOCAL_HOST_KEY] = local_metrics
            _update_sticky_host_meta_locked(LOCAL_HOST_KEY, local_metrics)
            if _metrics_sig(prev_local) != _metrics_sig(local_metrics):
                local_changed = True
                _TELEMETRY_VERSION += 1

    with _LOCK:
        hosts = sorted(_POLL_HOSTS)
        hosts_to_poll = [h for h in hosts if h not in _REMOTE_INFLIGHT]
        for h in hosts_to_poll:
            _REMOTE_INFLIGHT.add(h)

    latency_changed = False
    if hosts and not stop.is_set():
        latency_changed = _poll_bridge_tunnel_latencies(hosts)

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

    return local_changed or latency_changed or remote_changed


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

_INTERNAL_NOTIF_PREFIX = 'kmux-internal:'

_REMOTE_PERSIST_PANE_VARS_PY_B64 = var_schema.build_remote_persist_py_b64()


def persist_pane_vars(
    host: str | None,
    session: str,
    updates: dict[str, str],
    *,
    background: bool = True,
) -> bool:
    """Persist durable pane-vars atomically on local or remote host (non-blocking mux-only SSH for remotes)."""
    sess = (session or '').strip()
    if not sess or sess.isdigit() or not zmx.is_valid_session_name(sess) or not isinstance(updates, dict):
        return False
    filtered = var_schema.filter_persisted_updates(updates)
    if not filtered:
        return False
    clean_host = (host or '').strip()
    if not clean_host or is_local_host(clean_host):
        return kmux_ctl.persist_pane_vars(sess, filtered)
    if not ssh_util.is_valid_host(clean_host):
        return False

    payload_json = json.dumps(filtered, separators=(',', ':'))
    remote_cmd = (
        f'python3 -c "import base64,sys; exec(base64.b64decode(sys.argv[1]))" '
        f'{_REMOTE_PERSIST_PANE_VARS_PY_B64} {shlex.quote(sess)} {shlex.quote(payload_json)}'
    )

    def _run_remote() -> bool:
        try:
            from . import mux_bridge
            ok_rpc, _res_rpc, err_rpc = mux_bridge.rpc_call(
                clean_host,
                'persist_pane_vars',
                {'batch': {sess: filtered}},
                timeout=3.0,
                require_cached_tunnel=True,
            )
            if ok_rpc:
                return True
            if err_rpc and err_rpc not in mux_bridge.RPC_FALLBACK_ERRORS:
                return False
            argv = ssh_util.ssh_argv(
                clean_host,
                remote_cmd,
                ssh_bin=SSH_BIN,
                stdin_null=True,
                disable_tty=True,
                batch_mode=True,
                mux_only=True,
                connect_timeout=3,
            )
            res = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4.0,
                check=False,
            )
            return res.returncode == 0
        except Exception:
            return False

    if background:
        threading.Thread(
            target=_run_remote,
            name=f'kitty-mux-pv-{clean_host}',
            daemon=True,
        ).start()
        return True
    return _run_remote()


def record_window_attach(window_id: int, now: float | None = None) -> None:
    """Record a zmx attach/reconnect timestamp for `window_id` so attach grace suppresses replayed alerts (P1-7)."""
    wid = int(window_id)
    ts = time.monotonic() if now is None else float(now)
    with _LOCK:
        _ATTACH_GRACE_TS[wid] = ts
        _ACTIVE_GRACE_WIDS.add(wid)


def clear_window_attach(window_id: int) -> None:
    """Remove attach-grace tracking for a closed window."""
    wid = int(window_id)
    with _LOCK:
        _ATTACH_GRACE_TS.pop(wid, None)
        _ACTIVE_GRACE_WIDS.discard(wid)


def _is_managed_zmx_window(window: Any) -> bool:
    ident = registry.resolve_pane_identity(window, register=False) or {}
    if ident.get('session') or ident.get('ws_id'):
        return True
    uv = getattr(window, 'user_vars', None) or {}
    return bool(uv.get('shpool_session') or uv.get('shpool_ws_id'))


def is_window_in_shpool_attach_grace(
    window: Any,
    grace_seconds: float = SHPOOL_ATTACH_ALERT_GRACE_SECONDS,
) -> bool:
    """Return True briefly after a managed zmx/shpool pane is created or reconnected to suppress replayed alerts."""
    if window is None or getattr(window, 'destroyed', False):
        return False
    if not _is_managed_zmx_window(window):
        return False
    wid = getattr(window, 'id', None)
    in_grace = False
    if wid is not None:
        with _LOCK:
            last_ts = _ATTACH_GRACE_TS.get(int(wid))
        if last_ts is not None:
            age_mono = time.monotonic() - last_ts
            if 0.0 <= age_mono < grace_seconds:
                in_grace = True
    if not in_grace:
        created_ns = getattr(window, 'created_at', 0) or 0
        if created_ns > 0:
            age_secs = (time.time_ns() - created_ns) / 1e9
            if 0.0 <= age_secs < grace_seconds:
                in_grace = True
    if in_grace and wid is not None:
        with _LOCK:
            _ACTIVE_GRACE_WIDS.add(int(wid))
    return in_grace


def consume_expired_attach_grace(
    windows: Any,
    grace_seconds: float = SHPOOL_ATTACH_ALERT_GRACE_SECONDS,
) -> bool:
    """Return True when at least one active attach-grace window has expired so tab bars redraw (P1-7)."""
    live_by_id: dict[int, Any] = {}
    for w in windows or ():
        if w is None or getattr(w, 'destroyed', False):
            continue
        wid = getattr(w, 'id', None)
        if wid is not None:
            live_by_id[int(wid)] = w
            # Track newly created windows currently inside grace so their expiry triggers a redraw.
            is_window_in_shpool_attach_grace(w, grace_seconds=grace_seconds)

    with _LOCK:
        tracked = list(_ACTIVE_GRACE_WIDS)

    expired = False
    for wid in tracked:
        w = live_by_id.get(wid)
        if w is None or not is_window_in_shpool_attach_grace(w, grace_seconds=grace_seconds):
            with _LOCK:
                _ACTIVE_GRACE_WIDS.discard(wid)
                last_ts = _ATTACH_GRACE_TS.get(wid)
                if w is None or (last_ts is not None and (time.monotonic() - last_ts) >= grace_seconds):
                    _ATTACH_GRACE_TS.pop(wid, None)
            expired = True
    return expired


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


def _is_tab_zoomed(tab: Any, live_windows: list[Any]) -> bool:
    if tab is None or len(live_windows) <= 1:
        return False
    lname = (
        getattr(tab, '_current_layout_name', '')
        or getattr(getattr(tab, 'current_layout', None), 'name', '')
        or getattr(tab, 'layout_name', '')
        or ''
    ).strip().lower()
    return lname == 'stack' or lname.startswith('stack:')


def unzoom_tab_if_switching_pane(tab: Any, target_win: Any) -> bool:
    """Unzoom a `stack`-layout tab to `splits` when focusing a different pane than the zoomed one.

    Prevents `Cmd+A` (`next_alert`) or `kmux-ctl focus` from focusing a hidden split pane while
    still in `stack` layout (which would unexpectedly zoom that pane fullscreen). Preserves zoom
    when `target_win` is already the zoomed active pane.
    """
    if tab is None or target_win is None:
        return False
    live_ws = [
        w for w in (getattr(tab, 'windows', ()) or ())
        if w is not None and not getattr(w, 'destroyed', False)
    ]
    if not _is_tab_zoomed(tab, live_ws):
        return False
    prev_win = getattr(tab, 'active_window', None)
    if prev_win is None or prev_win is target_win:
        return False
    pid = getattr(prev_win, 'id', None)
    tid = getattr(target_win, 'id', None)
    if pid is not None and tid is not None and pid == tid:
        return False
    with suppress(Exception):
        tab.goto_layout('splits')
        return True
    return False


def clear_tab_alerts(
    boss: Any,
    tab: Any,
    fallback_window: Any = None,
    from_draw: bool = False,
    *,
    all_panes: bool = False,
) -> bool:
    """Clear notifications, bells, done/error agent alerts, and desktop notifs for visible panes in a tab.

    When `tab` is zoomed (`stack` layout with >1 live window) and `all_panes=False`, clears ONLY
    `tab.active_window` so hidden stacked panes do not lose unseen alerts (P1-3).
    """
    all_live = [
        w for w in (getattr(tab, 'windows', ()) or ())
        if w is not None and not getattr(w, 'destroyed', False)
    ] if tab is not None else []
    if not all_live and fallback_window is not None and not getattr(fallback_window, 'destroyed', False):
        all_live = [fallback_window]
    if not all_live:
        return False

    if not all_panes and _is_tab_zoomed(tab, all_live):
        active_w = getattr(tab, 'active_window', None) or fallback_window
        if active_w is not None and not getattr(active_w, 'destroyed', False):
            windows = [active_w]
        else:
            windows = [all_live[0]]
    else:
        windows = all_live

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
        if clear_window_program_status(w, unseen_only=True, from_draw=from_draw):
            dirty = True

    if nm is not None and win_ids:
        in_prog = getattr(nm, 'in_progress_notification_commands', None)
        if in_prog:
            to_close = [
                (nid, cmd)
                for nid, cmd in list(in_prog.items())
                if getattr(cmd, 'channel_id', None) in win_ids
                and not str(getattr(cmd, 'identifier', '') or '').startswith(_INTERNAL_NOTIF_PREFIX)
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


def clear_window_program_status(
    window: Any,
    *,
    unseen_only: bool = False,
    from_draw: bool = False,
) -> bool:
    """Clear Kitty native OSC 7501 `program_status` on `window`.

    When `unseen_only=True`, clears only `done`/`error` records (matching Kitty's
    `ProgramStatus.on_seen_by_user()`). Otherwise clears all records on the window.
    """
    if window is None or getattr(window, 'destroyed', False):
        return False
    ps = getattr(window, 'program_status', None)
    if ps is None:
        return False

    from . import tab_model

    if unseen_only:
        had_unseen = tab_model.program_status_to_agent_status(ps) in ('done', 'error')
        if not from_draw:
            seen_fn = getattr(window, 'program_status_seen_by_user', None)
            if callable(seen_fn):
                with suppress(Exception):
                    seen_fn()
                return had_unseen
        on_seen = getattr(ps, 'on_seen_by_user', None)
        if callable(on_seen):
            with suppress(Exception):
                return bool(on_seen())
        if isinstance(ps, list):
            kept = [
                r for r in ps
                if tab_model.program_status_to_agent_status([r]) not in ('done', 'error')
            ]
            if len(kept) != len(ps):
                ps[:] = kept
                return True
        return False

    clear_fn = getattr(ps, 'clear', None)
    if callable(clear_fn):
        with suppress(Exception):
            changed = bool(clear_fn())
            if changed and not from_draw:
                chg_fn = getattr(window, 'program_status_changed', None)
                if callable(chg_fn):
                    with suppress(Exception):
                        chg_fn()
            return changed
    if isinstance(ps, list) and ps:
        ps.clear()
        return True
    return False

_EXEC_WRAPPERS = frozenset({
    'env', 'nice', 'nohup', 'timeout', 'stdbuf', 'caffeinate', 'setsid', 'time', 'exec', 'sudo',
})
_INTERPRETERS = frozenset({
    'node', 'nodejs', 'bun', 'deno', 'python', 'python3', 'ruby', 'perl',
    'npx', 'uvx', 'pnpm', 'yarn', 'tsx', 'ts-node', 'sh', 'bash', 'zsh', 'dash',
})
_RUNNER_SUBCMDS = frozenset({'exec', 'dlx', 'run'})
_ENV_ASSIGN_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=')
_PYTHON_VER_RE = re.compile(r'^python\d+(?:\.\d+)*$')
_TIMEOUT_DUR_RE = re.compile(r'^\d+(?:\.\d+)?[smhd]?$')
_APP_ID_FLAGS = frozenset({'--app_data_dir', '--app-data-dir', '--app_name', '--app-name'})
_AGENT_ENTRYPOINT_SUBDIRS = frozenset({'bin', 'dist'})


def _tok_is_agent_exec(tok: str, agent_cmds: set[str], *, allow_parent: bool = False) -> bool:
    t = (tok or '').strip().rstrip('/')
    if not t:
        return False
    base = os.path.basename(t).lstrip('-')
    if base in agent_cmds:
        return True
    if allow_parent:
        parent_dir = os.path.dirname(t).rstrip('/')
        parent = os.path.basename(parent_dir)
        if parent in agent_cmds:
            return True
        if parent in _AGENT_ENTRYPOINT_SUBDIRS:
            grandparent = os.path.basename(os.path.dirname(parent_dir).rstrip('/'))
            if grandparent in agent_cmds:
                return True
    return False


def _argv_matches_agent(argv: list[str] | tuple[str, ...] | None, agent_cmds: set[str], _depth: int = 0) -> bool:
    """Return True iff `argv` executes an agent in `agent_cmds` (never matching arbitrary file arguments, P1-9)."""
    if not argv or not agent_cmds or _depth > 4:
        return False
    toks = [str(a).strip() for a in argv if str(a).strip()]
    if not toks:
        return False

    idx = 0
    for _ in range(6):
        if idx >= len(toks):
            return False
        tok = toks[idx]
        if _tok_is_agent_exec(tok, agent_cmds):
            return True
        base = os.path.basename(tok.rstrip('/')).lstrip('-').lower()
        if base in _EXEC_WRAPPERS:
            idx += 1
            if base == 'env':
                while idx < len(toks):
                    t = toks[idx]
                    if t in ('-u', '-C', '-S', '-P'):
                        idx += 2
                    elif t.startswith('-') or _ENV_ASSIGN_RE.match(t):
                        idx += 1
                    else:
                        break
            elif base == 'timeout':
                while idx < len(toks) and toks[idx].startswith('-'):
                    if toks[idx] in ('-k', '-s', '--kill-after', '--signal'):
                        idx += 2
                    else:
                        idx += 1
                if idx < len(toks) and _TIMEOUT_DUR_RE.match(toks[idx]):
                    idx += 1
            elif base == 'nice':
                while idx < len(toks) and toks[idx].startswith('-'):
                    idx += 2 if toks[idx] in ('-n', '--adjustment') else 1
            elif base == 'stdbuf':
                while idx < len(toks) and toks[idx].startswith('-'):
                    idx += 2 if toks[idx] in ('-i', '-o', '-e') else 1
            elif base == 'sudo':
                while idx < len(toks) and toks[idx].startswith('-'):
                    idx += 2 if toks[idx] in ('-u', '-g', '-C', '-h', '-p', '-r', '-t') else 1
            elif base == 'caffeinate':
                while idx < len(toks) and toks[idx].startswith('-'):
                    idx += 2 if toks[idx] in ('-t', '-w') else 1
            else:
                while idx < len(toks) and toks[idx].startswith('-'):
                    idx += 1
            continue

        if base in _INTERPRETERS or _PYTHON_VER_RE.match(base):
            j = idx + 1
            while j < len(toks):
                arg = toks[j]
                if arg in ('-m', '--module'):
                    return (j + 1 < len(toks)) and _tok_is_agent_exec(toks[j + 1], agent_cmds)
                if arg == '-c' and base in ('sh', 'bash', 'zsh', 'dash'):
                    if j + 1 < len(toks):
                        try:
                            sub = shlex.split(toks[j + 1])
                        except ValueError:
                            sub = toks[j + 1].split()
                        return _argv_matches_agent(sub, agent_cmds, _depth + 1)
                    return False
                if arg in ('-c', '-e', '--eval', '-p', '--print'):
                    return False
                if arg in ('-r', '--require', '--import', '-I', '-C', '-W', '-X', '--prefix', '--cwd', '--from', '--with'):
                    j += 2
                    continue
                if arg.startswith('-'):
                    j += 1
                    continue
                if base in ('npx', 'pnpm', 'yarn', 'uvx') and arg.lower() in _RUNNER_SUBCMDS:
                    j += 1
                    continue
                # First non-flag positional token is the executed script/package; stop before data args.
                return _tok_is_agent_exec(arg, agent_cmds, allow_parent=True)
            return False

        # Non-interpreter binary: only check explicit app-identity flags (e.g. --app_data_dir=myagent),
        # never positional file arguments like `nvim .../myagent/cli/statusline.py`.
        j = idx + 1
        while j < len(toks):
            arg = toks[j]
            if '=' in arg:
                fk, fv = arg.split('=', 1)
                if fk in _APP_ID_FLAGS and _tok_is_agent_exec(fv, agent_cmds):
                    return True
            elif arg in _APP_ID_FLAGS and j + 1 < len(toks):
                if _tok_is_agent_exec(toks[j + 1], agent_cmds):
                    return True
                j += 2
                continue
            j += 1
        return False
    return False


def _is_local_agent_running(window: Any, agent_cmds: set[str]) -> bool:
    if window is None or getattr(window, 'destroyed', False) or not agent_cmds:
        return False
    child = getattr(window, 'child', None)
    if child is None:
        return False
    for proc in getattr(child, 'foreground_processes', None) or ():
        if _argv_matches_agent(proc.get('cmdline'), agent_cmds):
            return True
    return _argv_matches_agent(getattr(child, 'argv', None), agent_cmds)


def _is_local_zmx_wrapper(window: Any) -> bool:
    """Return True when Kitty's direct child process is `ssh.py` or `zmx` (so live agent lives in zmx PTY)."""
    if window is None or getattr(window, 'destroyed', False):
        return False
    child = getattr(window, 'child', None)
    if child is None:
        return False
    argv = getattr(child, 'argv', None) or ()
    for tok in argv:
        base = os.path.basename(str(tok))
        if base in ('ssh.py', 'mux_attach.py', 'zmx'):
            return True
    for proc in getattr(child, 'foreground_processes', None) or ():
        cmd = proc.get('cmdline') or ()
        if cmd and os.path.basename(str(cmd[0])) == 'zmx':
            return True
    return False


def _is_remote_agent_cmd(comm: str, args: str, agent_cmds: set[str]) -> bool:
    if not agent_cmds:
        return False
    c_base = os.path.basename((comm or '').strip()).lstrip('-')
    if c_base in agent_cmds:
        return True
    raw_args = (args or '').strip()
    if not raw_args:
        return False
    try:
        argv = shlex.split(raw_args)
    except ValueError:
        argv = raw_args.split()
    return _argv_matches_agent(argv, agent_cmds)


_LOCAL_SHELL_NAMES = frozenset({
    'sh', 'bash', 'zsh', 'fish', 'dash', 'ksh', 'mksh', 'tcsh', 'csh', 'ash', 'nu', 'elvish', 'login',
})


def _has_local_non_shell_fg_process(window: Any) -> bool:
    if window is None or getattr(window, 'destroyed', False):
        return False
    child = getattr(window, 'child', None)
    if child is None:
        return False
    fg_procs = getattr(child, 'foreground_processes', None) or ()
    if fg_procs:
        for proc in fg_procs:
            cmd = proc.get('cmdline') or ()
            if not cmd:
                continue
            base = os.path.basename(str(cmd[0])).lstrip('-').lower()
            if base and base not in _LOCAL_SHELL_NAMES:
                return True
        return False
    argv = getattr(child, 'argv', None) or ()
    if argv:
        base = os.path.basename(str(argv[0])).lstrip('-').lower()
        return bool(base and base not in _LOCAL_SHELL_NAMES)
    return False


def effective_agent_status(window: Any) -> str:
    """Shared effective status from Kitty OSC 7501 (`window.program_status`) for `tab_bar.py` and `watcher.py`.

    Uses live ``foreground_processes`` locally and ``telemetry``'s ``session_cmds``
    (with ``SESS_IDLE`` sentinel ``('', '')``) remotely so crashed processes never leave
    transient states (``working``/``blocked``/``idle``) stuck, while preserving Kitty's
    native OSC 7501 unseen completion states (``done``/``error``) and arbitrary live
    OSC 7501 emitters.
    """
    if window is None or getattr(window, 'destroyed', False):
        return ''
    from . import tab_model

    rec = tab_model.extract_program_status_record(window)
    st = tab_model.program_status_to_agent_status([rec] if rec else [])
    rec_app = (rec.get('app') or '').strip().lower() if rec else ''
    ctx = detect_remote_context(window)
    sb = (mux_config.load_config().get('statusbar') or {})
    agent_cmds = {str(c) for c in (sb.get('agent_commands') or ()) if c}
    agent_cmds_lower = {c.lower() for c in agent_cmds}
    # If the OSC 7501 record names an explicit agent app, verify an agent process is still running.
    app_is_tracked_agent = bool(rec_app and rec_app in agent_cmds_lower)
    sess = (ctx.get('session') or '').strip()
    if sess:
        metrics = get_host_telemetry(ctx['host'])
        scmds = metrics.get('session_cmds') if isinstance(metrics, dict) else None
        if isinstance(scmds, dict) and sess in scmds:
            rcmd = scmds[sess]
            if isinstance(rcmd, (tuple, list)) and len(rcmd) >= 2:
                # SESS_IDLE ('', ''): foreground process is the shell itself -> clear transient states,
                # preserve unseen completion states (done/error) until focus (matching Kitty OSC 7501).
                if not rcmd[0] and not rcmd[1]:
                    return st if st in ('done', 'error') else ''
                if agent_cmds:
                    if _is_remote_agent_cmd(str(rcmd[0]), str(rcmd[1]), agent_cmds):
                        return st if st in AGENT_STATUS_VALUES else 'idle'
                    schains = metrics.get('session_cmd_chains') if isinstance(metrics, dict) else None
                    if isinstance(schains, dict):
                        for c_comm, c_args in schains.get(sess) or ():
                            if _is_remote_agent_cmd(str(c_comm), str(c_args), agent_cmds):
                                return st if st in AGENT_STATUS_VALUES else 'idle'
                    if app_is_tracked_agent:
                        return ''
                return st if st in ('running', 'needs_input', 'done', 'error') else ''
        elif is_local_host(ctx['host']) and (bool(scmds) or _is_local_zmx_wrapper(window)):
            # Local zmx telemetry is either active (brand-new session not polled yet) or
            # cold-starting before first poll; don't fall back to inspecting Kitty's
            # `ssh.py` / `zmx attach` wrapper process.
            return st if st in AGENT_STATUS_VALUES else ''
    if not ctx['host'] or is_local_host(ctx['host']):
        if _is_local_agent_running(window, agent_cmds):
            return st if st in AGENT_STATUS_VALUES else 'idle'
        if not _has_local_non_shell_fg_process(window):
            return st if st in ('done', 'error') else ''
        if app_is_tracked_agent:
            return ''
        return st if st in ('running', 'needs_input', 'done', 'error') else ''
    return st if st in AGENT_STATUS_VALUES else ''


def detect_remote_context(window: Any) -> dict[str, str | None]:
    """Return `{'host': str|None, 'session': str|None, 'cwd': str|None}` for a Kitty Window."""
    if window is None or getattr(window, 'destroyed', False) or is_window_auto_hide_bar(window):
        return {'host': None, 'session': None, 'cwd': None}
    return remote_context.detect_remote_context(window)


def resolve_window_cwd(
    window: Any,
    *,
    ctx: dict[str, str | None] | None = None,
    host: str | None = None,
) -> str | None:
    """Single source of truth for a Kitty pane's effective CWD.

    Resolution order:
      1. Fresh (`ok=True`) live `telemetry` `session_cwds` for the pane's managed `zmx` session
         (from `/proc/<pid>/cwd` or `lsof`, authoritative even after `cd ... && app`).
      2. Window's reported `remote_cwd` (`ctx['cwd']`, kept synced by watcher during live polls
         and immediately reflecting newer shell OSC updates when telemetry polling fails).
      3. Sticky `telemetry` `session_cwds` fallback when `remote_cwd` is unset during disconnects (>45s).
      4. For local windows, `window.cwd_of_child`.
    """
    if window is None or getattr(window, 'destroyed', False):
        return None
    eff_ctx = ctx if ctx is not None else detect_remote_context(window)
    eff_host = (host or eff_ctx.get('host') or '').strip()
    sess = (eff_ctx.get('session') or '').strip()
    if sess:
        live = get_fresh_session_cwd(eff_host or LOCAL_HOST_ALIAS, sess)
        if live:
            return live
    cwd = remote_context.sanitize_cwd(eff_ctx.get('cwd'))
    if cwd:
        return cwd
    if sess:
        sticky_cwd = get_cached_session_cwd(eff_host or LOCAL_HOST_ALIAS, sess)
        if sticky_cwd:
            return sticky_cwd
    if not eff_host or is_local_host(eff_host):
        with suppress(Exception):
            child_cwd = remote_context.sanitize_cwd(getattr(window, 'cwd_of_child', None))
            if child_cwd:
                return child_cwd
    return None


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
    scoped_hosts = None if (hosts is None or include_all_config_hosts) else set(hosts)
    clear_telemetry_cache(clear_sticky=False, hosts=scoped_hosts)
    _ws_state.clear_ws_owners_cache()
    return closed
