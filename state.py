"""Workspace state, remote context detection, and SSH/zmx helpers for kitty-mux.

Thin compatibility facade over the shared foundation modules (`registry`,
`remote_context`, `ssh_util`, `zmx`, `json_store`) so existing callers and
external `~/.config/kitty/kitty_mux.d/*.py` plugins keep working seamlessly.
"""

from __future__ import annotations

from contextlib import suppress
import os
import re
import shlex
import subprocess
from typing import Any

from . import json_store
from . import registry
from . import remote_context
from . import ssh_util
from . import zmx

SSH_BIN = ssh_util.get_ssh_bin()
LOCAL_HOST_ALIAS = ssh_util.LOCAL_HOST_ALIAS

OPEN_WORKSPACES_FILE = registry.OPEN_WORKSPACES_FILE
SESSION_COLORS_FILE = registry.SESSION_COLORS_FILE
SESSION_ORDERS_FILE = registry.SESSION_ORDERS_FILE
SESSION_COLOR_POOL = registry.SESSION_COLOR_POOL

# Re-exported shared registry functions
is_local_host = ssh_util.is_local_host
find_local_zmx = zmx.find_local_zmx
find_local_shpool = zmx.find_local_zmx
_local_zmx_env = zmx.local_zmx_env
_local_shpool_env = zmx.local_zmx_env
_parse_zmx_list_output = zmx.parse_zmx_list

get_session_color = registry.get_session_color
get_or_assign_session_color = registry.get_or_assign_session_color
set_session_color = registry.set_session_color
all_session_colors = registry.all_session_colors

make_kitty_session_name = registry.make_kitty_session_name
canonical_session_key = registry.canonical_session_key
window_session_name = registry.window_session_name
tab_session_name = registry.tab_session_name
set_tab_session_name = registry.set_tab_session_name
os_window_id_for_window = registry.os_window_id_for_window

register_os_window_workspace = registry.register_os_window_workspace
get_os_window_workspace = registry.get_os_window_workspace
get_workspace = registry.get_os_window_workspace
get_workspace_for_window = registry.get_workspace_for_window
get_active_workspace_for_os_window = registry.get_active_workspace_for_os_window
get_workspaces_in_os_window = registry.get_workspaces_in_os_window
all_workspaces = registry.all_workspaces
find_workspace = registry.find_workspace
update_os_window_workspace_name = registry.update_os_window_workspace_name
allocate_next_pane_seq = registry.allocate_next_pane_seq
mark_os_window_detached = registry.mark_os_window_detached
set_os_window_detaching = registry.set_os_window_detaching
mark_all_workspaces_detaching = registry.mark_all_workspaces_detaching
unregister_os_window_workspace = registry.unregister_os_window_workspace

record_session_active_tab = registry.record_session_active_tab
get_session_active_tab = registry.get_session_active_tab
load_session_orders_disk = registry.load_session_orders_disk
get_ordered_sessions_in_os_window = registry.get_ordered_sessions_in_os_window
reorder_session_in_os_window = registry.reorder_session_in_os_window

feed_ws_owners = registry.feed_ws_owners
get_ws_owners = registry.get_ws_owners
clear_ws_owners_cache = registry.clear_ws_owners_cache

detect_remote_context = remote_context.detect_remote_context
is_control_master_alive = ssh_util.is_control_master_alive


def all_os_window_workspaces() -> dict[int, dict[str, Any]]:
    return {ow: dict(m) for (ow, _), m in registry.all_workspaces().items()}


def sync_tab_bar_filter(boss: Any) -> str:
    """Keep Kitty's tab_bar_filter matching EVERY OS window's active session."""
    if boss is None:
        return ''
    active_sessions: list[str] = []
    seen: set[str] = set()
    has_empty = False
    dirty_tms: list[Any] = []
    for tm in getattr(boss, 'all_tab_managers', ()) or ():
        for t in getattr(tm, 'tabs', ()) or ():
            expected_sn = tab_session_name(t)
            if (getattr(t, 'created_in_session_name', None) or '') != expected_sn:
                with suppress(Exception):
                    t.created_in_session_name = expected_sn
                dirty_tms.append(tm)
        active_tab = getattr(tm, 'active_tab', None)
        if active_tab is None:
            continue
        sn = tab_session_name(active_tab)
        if sn:
            if sn not in seen:
                seen.add(sn)
                active_sessions.append(sn)
        else:
            has_empty = True
    parts = [f'session:^{re.escape(sn)}$' for sn in sorted(active_sessions)]
    if has_empty:
        parts.append('session:^$')
    expr = ' or '.join(parts) if parts else 'session:~'
    try:
        from kitty.fast_data_types import get_options
        opts = get_options()
        if getattr(opts, 'tab_bar_filter', '') != expr:
            opts.tab_bar_filter = expr
            for tm in getattr(boss, 'all_tab_managers', ()) or ():
                with suppress(Exception):
                    tm.mark_tab_bar_dirty()
        elif dirty_tms:
            for tm in dirty_tms:
                with suppress(Exception):
                    tm.mark_tab_bar_dirty()
    except Exception:
        pass
    return expr


# --- Open-workspaces snapshot across Kitty Cmd+Q restarts ---

def save_open_workspaces_snapshot(boss: Any) -> list[dict[str, Any]]:
    """Persist currently attached remote workspaces (preserving OS window grouping) for auto-reattach."""
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    os_map = getattr(boss, 'os_window_map', {}) or {}
    for (os_wid, _sname), meta in registry.all_workspaces().items():
        if os_wid not in os_map:
            continue
        if meta.get('detached'):
            continue
        host = (meta.get('host') or '').strip()
        ws_id = (meta.get('ws_id') or '').strip()
        if not host or not ws_id or (host, ws_id) in seen:
            continue
        seen.add((host, ws_id))
        items.append({
            'host': host,
            'ws_id': ws_id,
            'ws_name': meta.get('ws_name') or ws_id,
            'os_window_group': os_wid,
        })
    json_store.atomic_write_json(OPEN_WORKSPACES_FILE, {'version': 1, 'workspaces': items}, indent=2)
    return items


def load_open_workspaces_snapshot() -> list[dict[str, Any]]:
    data = json_store.read_json(OPEN_WORKSPACES_FILE)
    if isinstance(data, dict):
        rows = data.get('workspaces')
        return rows if isinstance(rows, list) else []
    return []


def clear_open_workspaces_snapshot() -> None:
    with suppress(OSError):
        if os.path.exists(OPEN_WORKSPACES_FILE):
            os.unlink(OPEN_WORKSPACES_FILE)


# --- Remote zmx session operations (safe ssh_argv + validated session names) ---

def list_remote_sessions(host: str, timeout: float = 0.8) -> list[tuple[str, str]]:
    """Return `[(name, status), ...]` from local or remote `zmx list`."""
    if not host:
        return []
    if is_local_host(host):
        zmx_bin = zmx.find_local_zmx()
        if not zmx_bin:
            return []
        try:
            res = subprocess.run(
                [zmx_bin, 'list'],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=zmx.local_zmx_env(),
                check=False,
            )
            if res.returncode != 0:
                return []
            return zmx.parse_zmx_list(res.stdout)
        except Exception:
            return []
    if not ssh_util.is_valid_host(host) or not ssh_util.is_control_master_alive(host):
        return []
    remote_body = zmx.REMOTE_ZMX_FIND_SH + '; [ -n "$ZMX" ] && exec "$ZMX" list'
    remote_cmd = f'sh -c {shlex.quote(remote_body)} 2>/dev/null'
    try:
        argv = ssh_util.ssh_argv(
            host,
            remote_cmd,
            stdin_null=True,
            disable_tty=True,
            control_master_no=True,
            batch_mode=True,
            connect_timeout=1,
        )
        res = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if res.returncode != 0:
            return []
        return zmx.parse_zmx_list(res.stdout)
    except Exception:
        return []


def next_unique_session_name(host: str, open_sessions: set[str], prefix: str = 's') -> str:
    """Pick the lowest unused zmx session name across both local Kitty panes and remote zmx list."""
    used = set(open_sessions)
    for name, _status in list_remote_sessions(host, timeout=0.6):
        used.add(name)
    n = 1
    while True:
        candidate = f'{prefix}{n}'
        if candidate not in used:
            return candidate
        n += 1


def kill_remote_sessions(host: str, sessions: list[str], timeout: float = 4.0) -> tuple[bool, str]:
    """Kill one or more local or remote `zmx` sessions."""
    clean: list[str] = []
    for s in sessions:
        if not s or not str(s).strip():
            continue
        try:
            clean.append(zmx.validate_session_name(str(s)))
        except ValueError as err:
            return (False, str(err))
    if not host or not clean:
        return (True, '')
    if is_local_host(host):
        zmx_bin = zmx.find_local_zmx()
        if not zmx_bin:
            return (False, 'zmx not found')
        try:
            res = subprocess.run(
                [zmx_bin, 'kill', '--force', *clean],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=zmx.local_zmx_env(),
                check=False,
            )
        except Exception as err:
            return (False, str(err))
        if res.returncode == 0:
            return (True, '')
        err = (res.stderr or res.stdout or '').strip()
        if 'not found' in err.lower() or 'no session' in err.lower():
            return (True, '')
        return (False, err or f'zmx kill exited {res.returncode}')
    try:
        quoted = ' '.join(shlex.quote(s) for s in clean)
        remote_body = (
            zmx.REMOTE_ZMX_FIND_SH
            + '; [ -n "$ZMX" ] && exec "$ZMX" kill --force "$@"; echo "zmx not found" >&2; exit 127'
        )
        remote_cmd = f'sh -c {shlex.quote(remote_body)} _ {quoted}'
        argv = ssh_util.ssh_argv(
            host,
            remote_cmd,
            stdin_null=True,
            disable_tty=True,
            batch_mode=True,
            connect_timeout=3,
        )
        res = subprocess.run(
            argv,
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
    if ('not found' in err.lower() or 'no session' in err.lower()) and 'zmx not found' not in err.lower():
        return (True, '')
    return (False, err or f'ssh exited {res.returncode}')


def reset_ssh_control_masters(
    hosts: set[str] | None = None,
    *,
    include_all_config_hosts: bool = False,
) -> list[str]:
    closed = ssh_util.reset_ssh_control_masters(
        hosts,
        include_all_config_hosts=include_all_config_hosts,
    )
    registry.clear_ws_owners_cache()
    return closed
