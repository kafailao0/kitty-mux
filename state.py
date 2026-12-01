"""Workspace state, remote context detection, and ownership tracking for kitty-shpool."""

from __future__ import annotations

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
import tempfile
import threading
import time
from typing import Any

SSH_BIN = (
    '/usr/local/bin/ssh'
    if (sys.platform == 'darwin' and os.path.exists('/usr/local/bin/ssh'))
    else (shutil.which('ssh') or 'ssh')
)
LOCAL_HOST_ALIAS = 'local'

_LOCK = threading.Lock()
_WORKSPACES: dict[tuple[int, str], dict[str, Any]] = globals().get('_WORKSPACES', {})
# Legacy alias kept in sync for any external module reading _OS_WINDOW_WORKSPACES
_OS_WINDOW_WORKSPACES: dict[int, dict[str, Any]] = globals().get('_OS_WINDOW_WORKSPACES', {})
_WS_OWNERS_CACHE: dict[str, tuple[dict[str, dict[str, Any]], float]] = {}
_WS_OWNERS_VERSION: int = 0

OPEN_WORKSPACES_FILE = os.path.expanduser('~/.local/state/kitty/open-workspaces.json')
SESSION_COLORS_FILE = os.path.expanduser('~/.local/state/kitty/session-colors.json')
SESSION_ORDERS_FILE = os.path.expanduser('~/.local/state/kitty/session-orders.json')

# Distinct Catppuccin Mocha accents for workspace sessions (teal is reserved for local,
# yellow is reserved for detached/alert states).
SESSION_COLOR_POOL: tuple[str, ...] = (
    'blue',
    'mauve',
    'green',
    'peach',
    'pink',
    'lavender',
    'maroon',
)
_SESSION_COLORS: dict[str, str] = globals().get('_SESSION_COLORS', {})
_SESSION_COLORS_MTIME: float = -1.0


def _load_session_colors_locked() -> None:
    global _SESSION_COLORS_MTIME
    try:
        st = os.stat(SESSION_COLORS_FILE)
        mtime = st.st_mtime
    except OSError:
        return
    if mtime == _SESSION_COLORS_MTIME:
        return
    try:
        with open(SESSION_COLORS_FILE, encoding='utf-8') as f:
            data = json.load(f)
        if isinstance(data, dict):
            cleaned = {
                str(k).strip(): str(v).strip().lower()
                for k, v in data.items()
                if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
            }
            _SESSION_COLORS.clear()
            _SESSION_COLORS.update(cleaned)
        _SESSION_COLORS_MTIME = mtime
    except Exception:
        pass


def _save_session_colors_locked() -> None:
    global _SESSION_COLORS_MTIME
    try:
        parent = os.path.dirname(SESSION_COLORS_FILE)
        os.makedirs(parent, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix='.sess-colors-', dir=parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(_SESSION_COLORS, f, indent=2, sort_keys=True)
            os.replace(tmp, SESSION_COLORS_FILE)
            _SESSION_COLORS_MTIME = os.stat(SESSION_COLORS_FILE).st_mtime
        except Exception:
            with suppress(OSError):
                os.unlink(tmp)
    except OSError:
        pass


def get_session_color(session_name: str | None) -> str | None:
    """Return the assigned Catppuccin color name for `session_name`, or None if unassigned."""
    sname = (session_name or '').strip()
    if not sname:
        return None
    with _LOCK:
        _load_session_colors_locked()
        return _SESSION_COLORS.get(sname)


def get_or_assign_session_color(session_name: str | None) -> str:
    """Return `session_name`'s color, auto-assigning the first unused pool color if needed."""
    sname = (session_name or '').strip()
    if not sname:
        return 'teal'
    with _LOCK:
        _load_session_colors_locked()
        existing = _SESSION_COLORS.get(sname)
        if existing:
            return existing
        # Prefer a color not used by any known session first, then not used by any active session
        active_snames = {sn for (_ow, sn) in _WORKSPACES.keys()}
        used_active = {_SESSION_COLORS[sn] for sn in active_snames if sn in _SESSION_COLORS}
        used_all = set(_SESSION_COLORS.values())
        chosen = ''
        for cand in SESSION_COLOR_POOL:
            if cand not in used_all:
                chosen = cand
                break
        if not chosen:
            for cand in SESSION_COLOR_POOL:
                if cand not in used_active:
                    chosen = cand
                    break
        if not chosen:
            chosen = SESSION_COLOR_POOL[len(_SESSION_COLORS) % len(SESSION_COLOR_POOL)]
        _SESSION_COLORS[sname] = chosen
        _save_session_colors_locked()
        return chosen


def set_session_color(session_name: str, color: str) -> str:
    """Explicitly assign `color` to `session_name` and persist to disk."""
    sname = (session_name or '').strip()
    cname = (color or '').strip().lower()
    if not sname or not cname:
        return ''
    with _LOCK:
        _load_session_colors_locked()
        _SESSION_COLORS[sname] = cname
        _save_session_colors_locked()
    return cname


def all_session_colors() -> dict[str, str]:
    with _LOCK:
        _load_session_colors_locked()
        return dict(_SESSION_COLORS)


def make_kitty_session_name(host: str, ws_id: str) -> str:
    """Deterministic native Kitty session name for a workspace."""
    return f'{(host or "").strip()}:{(ws_id or "").strip()}'


def window_session_name(window: Any) -> str:
    """Return the Kitty native session name (or user_var-derived fallback) for a window."""
    if window is None:
        return ''
    sname = (getattr(window, 'created_in_session_name', None) or '').strip()
    if sname:
        return sname
    uv = getattr(window, 'user_vars', None) or {}
    h = (uv.get('shpool_host') or '').strip()
    wid = (uv.get('shpool_ws_id') or '').strip()
    if h and wid:
        return make_kitty_session_name(h, wid)
    return ''


def tab_session_name(tab: Any) -> str:
    """Return the Kitty native session name (or user_var-derived fallback) for a tab."""
    if tab is None:
        return ''
    sname = (getattr(tab, 'active_session_name', None) or '').strip()
    if sname:
        return sname
    for w in getattr(tab, 'windows', ()):
        if getattr(w, 'destroyed', False):
            continue
        ws = window_session_name(w)
        if ws:
            return ws
    return ''


def set_tab_session_name(tab: Any, session_name: str) -> None:
    """Update Kitty's native session name on both `tab` and all of its live windows."""
    if tab is None:
        return
    sn = (session_name or '').strip()
    if (getattr(tab, 'created_in_session_name', None) or '') != sn:
        with suppress(Exception):
            tab.created_in_session_name = sn
    for w in getattr(tab, 'windows', ()):
        if getattr(w, 'destroyed', False):
            continue
        if (getattr(w, 'created_in_session_name', None) or '') != sn:
            with suppress(Exception):
                w.created_in_session_name = sn


def sync_tab_bar_filter(boss: Any) -> str:
    """Keep Kitty's tab_bar_filter matching EVERY OS window's active session.

    Kitty's built-in `session:~` only tracks the globally focused OS window's session,
    which hides inactive tabs in unfocused OS windows (e.g. a Local window with
    `session=last` when a remote OS window is focused). Setting `tab_bar_filter` to
    the OR of each OS window's active session keeps every OS window's active session
    tabs visible simultaneously while still hiding inactive sessions in each window.
    """
    if boss is None:
        return ''
    active_sessions: list[str] = []
    seen: set[str] = set()
    has_empty = False
    dirty_tms: list[Any] = []
    for tm in getattr(boss, 'all_tab_managers', ()) or ():
        # Self-heal any tab whose Kitty `tab.created_in_session_name` drifted from
        # its windows' session (Kitty's `tab_bar_filter` matches `tab.created_in_session_name`).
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


def is_local_host(host: str | None) -> bool:
    return bool(host and host.strip().lower() == LOCAL_HOST_ALIAS)


def find_local_zmx() -> str | None:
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


find_local_shpool = find_local_zmx


def _local_zmx_env() -> dict[str, str]:
    env = dict(os.environ)
    env['ZMX_NO_DETACH_KEY'] = '1'
    if sys.platform.startswith('linux'):
        env.setdefault('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')
    return env


_local_shpool_env = _local_zmx_env

# Options that take a following argument in `ssh` CLI parsing
_SSH_VALUE_OPTS = frozenset(
    'BbcDEeFIiJLlmOopQRSWw'
)


# --- OS-window / session <-> workspace registry ---

def _sync_legacy_os_window_map_locked() -> None:
    _OS_WINDOW_WORKSPACES.clear()
    for (owid, _sname), meta in _WORKSPACES.items():
        _OS_WINDOW_WORKSPACES[owid] = meta


def _resolve_key_locked(os_wid: int | None, session_name: str | None = None) -> tuple[int, str] | None:
    if os_wid is None:
        return None
    if session_name:
        key = (os_wid, session_name)
        return key if key in _WORKSPACES else None
    matches = [k for k in _WORKSPACES if k[0] == os_wid]
    if len(matches) == 1:
        return matches[0]
    return None


def register_os_window_workspace(
    os_wid: int,
    *,
    host: str,
    ws_id: str,
    ws_name: str,
    client_id: str,
    owner_host: str,
    generation: int = 1,
    next_pane_seq: int = 2,
    detached: bool = False,
    detaching: bool = False,
    taken_over_by: str = '',
    session_name: str | None = None,
) -> str:
    sname = (session_name or '').strip() or make_kitty_session_name(host, ws_id)
    with _LOCK:
        entry = {
            'os_wid': os_wid,
            'session_name': sname,
            'host': host,
            'ws_id': ws_id,
            'ws_name': ws_name or ws_id,
            'client_id': client_id,
            'owner_host': owner_host,
            'generation': int(generation),
            'next_pane_seq': int(next_pane_seq),
            'detached': bool(detached),
            'detaching': bool(detaching),
            'taken_over_by': taken_over_by,
        }
        _WORKSPACES[(os_wid, sname)] = entry
        _sync_legacy_os_window_map_locked()
        if not detached and host and ws_id:
            prev_entry = _WS_OWNERS_CACHE.get(host)
            prev_map = dict(prev_entry[0]) if prev_entry else {}
            cur_info = prev_map.get(ws_id)
            cur_gen = int(cur_info.get('generation') or 0) if isinstance(cur_info, dict) else 0
            if int(generation) >= cur_gen:
                prev_map[ws_id] = {
                    'owner_client_id': client_id,
                    'owner_host': owner_host,
                    'name': ws_name or ws_id,
                    'generation': int(generation),
                }
                _WS_OWNERS_CACHE[host] = (prev_map, time.monotonic())
    return sname


register_workspace = register_os_window_workspace


def get_os_window_workspace(
    os_wid: int | None,
    session_name: str | None = None,
) -> dict[str, Any] | None:
    if os_wid is None:
        return None
    with _LOCK:
        key = _resolve_key_locked(os_wid, session_name)
        if key is None:
            return None
        meta = _WORKSPACES.get(key)
        return dict(meta) if meta else None


get_workspace = get_os_window_workspace


def os_window_id_for_window(window: Any) -> int | None:
    """Resolve the OS window ID for a Kitty Window (via direct attr or tabref -> tab_manager)."""
    if window is None:
        return None
    os_wid = getattr(window, 'os_window_id', None)
    if os_wid is not None:
        return os_wid
    tabref = getattr(window, 'tabref', None)
    if callable(tabref):
        with suppress(Exception):
            tab = tabref()
            if tab is not None:
                t_owid = getattr(tab, 'os_window_id', None)
                if t_owid is not None:
                    return t_owid
                tm_ref = getattr(tab, 'tab_manager_ref', None)
                tm = tm_ref() if callable(tm_ref) else None
                if tm is not None:
                    return getattr(tm, 'os_window_id', None)
    return None


# (os_window_id, session_name) -> last active tab_id for preserving tab focus on Cmd+E
_LAST_ACTIVE_TAB: dict[tuple[int, str], int] = {}


def record_session_active_tab(os_wid: int | None, session_name: str, tab_id: int | None) -> None:
    if os_wid is None or not session_name or tab_id is None:
        return
    with _LOCK:
        _LAST_ACTIVE_TAB[(os_wid, session_name)] = int(tab_id)


def get_session_active_tab(os_wid: int | None, session_name: str) -> int | None:
    if os_wid is None or not session_name:
        return None
    with _LOCK:
        return _LAST_ACTIVE_TAB.get((os_wid, session_name))


def get_workspace_for_window(window: Any) -> dict[str, Any] | None:
    """Resolve the workspace entry for a specific Kitty window (session-aware)."""
    if window is None:
        return None
    os_wid = os_window_id_for_window(window)
    if os_wid is None:
        return None
    sname = window_session_name(window)
    uv = getattr(window, 'user_vars', None) or {}
    with _LOCK:
        if sname:
            meta = _WORKSPACES.get((os_wid, sname))
            if meta is not None:
                return dict(meta)
        # Fallback: single workspace in OS window only when window is actually a workspace pane
        if uv.get('shpool_ws_id') or uv.get('shpool_host'):
            matches = [m for (ow, _), m in _WORKSPACES.items() if ow == os_wid]
            if len(matches) == 1:
                return dict(matches[0])
    return None


def get_active_workspace_for_os_window(boss: Any, os_wid: int | None) -> dict[str, Any] | None:
    """Resolve the currently active workspace session in an OS window."""
    if os_wid is None:
        return None
    tm = (getattr(boss, 'os_window_map', None) or {}).get(os_wid) if boss is not None else None
    if tm is not None:
        active_tab = getattr(tm, 'active_tab', None)
        if active_tab is not None:
            sname = tab_session_name(active_tab)
            if sname:
                found = get_os_window_workspace(os_wid, sname)
                if found is not None:
                    return found
            active_win = getattr(active_tab, 'active_window', None)
            if active_win is not None:
                found = get_workspace_for_window(active_win)
                if found is not None:
                    return found
    return get_os_window_workspace(os_wid)


# os_window_id -> ordered list of session_name (including '__local__')
_SESSION_ORDERS: dict[int, list[str]] = {}
_SESSION_ORDERS_LOADED = False


def _load_session_orders_locked() -> None:
    global _SESSION_ORDERS_LOADED
    if _SESSION_ORDERS_LOADED:
        return
    _SESSION_ORDERS_LOADED = True
    try:
        with open(SESSION_ORDERS_FILE, encoding='utf-8') as f:
            data = json.load(f)
        if isinstance(data, dict):
            for k, v in data.items():
                if str(k).isdigit() and isinstance(v, list):
                    _SESSION_ORDERS[int(k)] = [str(s) for s in v if s]
    except Exception:
        pass


def _save_session_orders_locked() -> None:
    try:
        os.makedirs(os.path.dirname(SESSION_ORDERS_FILE), mode=0o700, exist_ok=True)
        payload = {str(k): list(v) for k, v in _SESSION_ORDERS.items() if v}
        with open(SESSION_ORDERS_FILE, 'w', encoding='utf-8') as f:
            json.dump(payload, f, separators=(',', ':'))
        os.chmod(SESSION_ORDERS_FILE, 0o600)
    except OSError:
        pass


def load_session_orders_disk() -> dict[int, list[str]]:
    """Read persisted per-OS-window session orders directly from disk (for external TUI processes)."""
    out: dict[int, list[str]] = {}
    try:
        with open(SESSION_ORDERS_FILE, encoding='utf-8') as f:
            data = json.load(f)
        if isinstance(data, dict):
            for k, v in data.items():
                if str(k).isdigit() and isinstance(v, list):
                    out[int(k)] = [str(s) for s in v if s]
    except Exception:
        pass
    return out


def get_ordered_sessions_in_os_window(boss: Any, os_wid: int | None) -> list[str]:
    """Return all live session names in `os_wid` (including '__local__' if present) in user order."""
    if os_wid is None:
        return []
    in_win = get_workspaces_in_os_window(os_wid)
    ws_snames = [m['session_name'] for m in in_win if m.get('session_name')]
    ws_set = set(ws_snames)
    has_local = False
    tm = (getattr(boss, 'os_window_map', None) or {}).get(os_wid) if boss is not None else None
    if tm is not None:
        for t in getattr(tm, 'tabs', ()) or ():
            if tab_session_name(t) not in ws_set:
                has_local = True
                break
    live_default: list[str] = (['__local__'] if has_local else []) + ws_snames
    live_set = set(live_default)
    with _LOCK:
        _load_session_orders_locked()
        saved = list(_SESSION_ORDERS.get(os_wid) or [])
    ordered = [s for s in saved if s in live_set]
    for s in live_default:
        if s not in ordered:
            ordered.append(s)
    return ordered


def reorder_session_in_os_window(
    boss: Any,
    os_wid: int | None,
    session_name: str,
    delta: int,
) -> list[str]:
    """Move `session_name` up (delta=-1) or down (delta=+1) within `os_wid`'s session order."""
    if os_wid is None or not session_name:
        return []
    ordered = get_ordered_sessions_in_os_window(boss, os_wid)
    if session_name not in ordered or len(ordered) <= 1:
        return ordered
    idx = ordered.index(session_name)
    new_idx = max(0, min(len(ordered) - 1, idx + delta))
    if new_idx != idx:
        ordered.pop(idx)
        ordered.insert(new_idx, session_name)
    with _LOCK:
        _load_session_orders_locked()
        _SESSION_ORDERS[os_wid] = list(ordered)
        _save_session_orders_locked()
    return ordered


def get_workspaces_in_os_window(os_wid: int | None) -> list[dict[str, Any]]:
    """Return all workspaces currently loaded in `os_wid` (in registration order)."""
    if os_wid is None:
        return []
    with _LOCK:
        return [dict(m) for (ow, _), m in _WORKSPACES.items() if ow == os_wid]


def all_workspaces() -> dict[tuple[int, str], dict[str, Any]]:
    """Return all registered workspaces keyed by `(os_wid, session_name)`."""
    with _LOCK:
        return {k: dict(v) for k, v in _WORKSPACES.items()}


def all_os_window_workspaces() -> dict[int, dict[str, Any]]:
    with _LOCK:
        return {ow: dict(m) for (ow, _), m in _WORKSPACES.items()}


def find_workspace(host: str, ws_id: str) -> tuple[int, str] | None:
    """Return `(os_wid, session_name)` if workspace `(host, ws_id)` is loaded."""
    with _LOCK:
        for (os_wid, sname), meta in _WORKSPACES.items():
            if meta.get('host') == host and meta.get('ws_id') == ws_id:
                return (os_wid, sname)
    return None


def find_os_window_for_workspace(host: str, ws_id: str) -> int | None:
    found = find_workspace(host, ws_id)
    return found[0] if found is not None else None


def update_os_window_workspace_name(
    os_wid: int,
    new_name: str,
    session_name: str | None = None,
) -> bool:
    clean = (new_name or '').strip()
    if not clean:
        return False
    with _LOCK:
        key = _resolve_key_locked(os_wid, session_name)
        meta = _WORKSPACES.get(key) if key is not None else None
        if meta and meta.get('ws_name') != clean:
            meta['ws_name'] = clean
            return True
    return False


def allocate_next_pane_seq(os_wid: int, session_name: str | None = None) -> int:
    with _LOCK:
        key = _resolve_key_locked(os_wid, session_name)
        meta = _WORKSPACES.get(key) if key is not None else None
        if not meta:
            return 1
        seq = max(1, int(meta.get('next_pane_seq') or 1))
        meta['next_pane_seq'] = seq + 1
        return seq


def mark_os_window_detached(
    os_wid: int,
    new_owner_host: str = '',
    session_name: str | None = None,
) -> None:
    with _LOCK:
        key = _resolve_key_locked(os_wid, session_name)
        meta = _WORKSPACES.get(key) if key is not None else None
        if meta:
            meta['detached'] = True
            meta['detaching'] = False
            meta['taken_over_by'] = new_owner_host


def set_os_window_detaching(
    os_wid: int,
    detaching: bool,
    session_name: str | None = None,
) -> None:
    with _LOCK:
        if session_name is None:
            for (ow, _), meta in _WORKSPACES.items():
                if ow == os_wid:
                    meta['detaching'] = bool(detaching)
            return
        meta = _WORKSPACES.get((os_wid, session_name))
        if meta:
            meta['detaching'] = bool(detaching)


def mark_all_workspaces_detaching() -> None:
    with _LOCK:
        for meta in _WORKSPACES.values():
            meta['detaching'] = True


def unregister_os_window_workspace(os_wid: int, session_name: str | None = None) -> None:
    with _LOCK:
        if session_name is not None:
            _WORKSPACES.pop((os_wid, session_name), None)
        else:
            for k in [k for k in _WORKSPACES if k[0] == os_wid]:
                _WORKSPACES.pop(k, None)
        _sync_legacy_os_window_map_locked()


# --- External telemetry piggyback hook for WS_OWNERS ---

def feed_ws_owners(host: str, owners: dict[str, dict[str, Any]]) -> None:
    """Allow an external telemetry poller to feed WS_OWNERS without duplicate SSH calls."""
    global _WS_OWNERS_VERSION
    if not host or not isinstance(owners, dict):
        return
    with _LOCK:
        merged = dict(owners)
        prev_entry = _WS_OWNERS_CACHE.get(host)
        if prev_entry:
            for ws_id, prev_info in prev_entry[0].items():
                if not isinstance(prev_info, dict):
                    continue
                new_info = merged.get(ws_id)
                if isinstance(new_info, dict):
                    prev_gen = int(prev_info.get('generation') or 0)
                    new_gen = int(new_info.get('generation') or 0)
                    if prev_gen > new_gen:
                        merged[ws_id] = prev_info
        _WS_OWNERS_CACHE[host] = (merged, time.monotonic())
        _WS_OWNERS_VERSION += 1


def get_ws_owners(host: str) -> tuple[dict[str, dict[str, Any]] | None, float]:
    with _LOCK:
        entry = _WS_OWNERS_CACHE.get(host)
        if entry is None:
            return (None, 0.0)
        return (dict(entry[0]), entry[1])


def get_ws_owners_version() -> int:
    with _LOCK:
        return _WS_OWNERS_VERSION


def clear_ws_owners_cache() -> None:
    global _WS_OWNERS_VERSION
    with _LOCK:
        _WS_OWNERS_CACHE.clear()
        _WS_OWNERS_VERSION += 1


# --- Open-workspaces snapshot across Kitty Cmd+Q restarts ---

def save_open_workspaces_snapshot(boss: Any) -> list[dict[str, Any]]:
    """Persist currently attached remote workspaces (preserving OS window grouping) for auto-reattach."""
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    os_map = getattr(boss, 'os_window_map', {}) or {}
    with _LOCK:
        snap = list(_WORKSPACES.items())
    for (os_wid, _sname), meta in snap:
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
    try:
        os.makedirs(os.path.dirname(OPEN_WORKSPACES_FILE), mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix='.open-ws-', dir=os.path.dirname(OPEN_WORKSPACES_FILE))
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump({'version': 1, 'workspaces': items}, f, indent=2)
            os.replace(tmp, OPEN_WORKSPACES_FILE)
        except Exception:
            with suppress(OSError):
                os.unlink(tmp)
    except OSError:
        pass
    return items


def load_open_workspaces_snapshot() -> list[dict[str, Any]]:
    try:
        with open(OPEN_WORKSPACES_FILE, encoding='utf-8') as f:
            data = json.load(f)
        rows = data.get('workspaces')
        return rows if isinstance(rows, list) else []
    except Exception:
        return []


def clear_open_workspaces_snapshot() -> None:
    with suppress(OSError):
        if os.path.exists(OPEN_WORKSPACES_FILE):
            os.unlink(OPEN_WORKSPACES_FILE)


# --- Remote context detection ---

def _extract_host_from_ssh_cmdline(cmdline: list[str]) -> tuple[str | None, str | None]:
    """Extract (host, shpool_session) from a kitty window's cmdline."""
    if not cmdline:
        return (None, None)

    # 1. Direct kitty_mux/ssh.py (or legacy kitty_shpool/ssh.py, shpool_ssh.py) invocation
    for idx, arg in enumerate(cmdline):
        base = os.path.basename(arg)
        if base in ('ssh.py', 'shpool_ssh.py') and (
            base == 'shpool_ssh.py' or 'kitty_mux' in arg or 'kitty_shpool' in arg
        ):
            session: str | None = None
            host: str | None = None
            i = idx + 1
            while i < len(cmdline):
                tok = cmdline[i]
                if tok in ('--session', '-s') and i + 1 < len(cmdline):
                    session = cmdline[i + 1]
                    i += 2
                elif tok.startswith('--session='):
                    session = tok.split('=', 1)[1]
                    i += 1
                elif tok in ('--dir', '-d', '--ws-id', '--client-id') and i + 1 < len(cmdline):
                    i += 2
                elif tok.startswith(('--dir=', '--ws-id=', '--client-id=')):
                    i += 1
                elif tok.startswith('-'):
                    i += 1
                else:
                    if host is None:
                        host = tok
                    i += 1
            if host:
                return (host, session)

    # 2. Direct `ssh` or `kitten ssh` invocation
    ssh_idx: int | None = None
    for idx, arg in enumerate(cmdline):
        base = os.path.basename(arg)
        if base == 'ssh':
            ssh_idx = idx
            break
    if ssh_idx is not None:
        i = ssh_idx + 1
        host = None
        while i < len(cmdline):
            tok = cmdline[i]
            if tok == '--':
                if i + 1 < len(cmdline):
                    host = cmdline[i + 1]
                break
            if tok.startswith('-') and len(tok) > 1:
                if len(tok) == 2 and tok[1] in _SSH_VALUE_OPTS:
                    i += 2
                    continue
                i += 1
                continue
            host = tok
            break
        if host:
            if '@' in host:
                host = host.split('@', 1)[1]
            return (host, None)

    return (None, None)


def detect_remote_context(window: Any) -> dict[str, str | None]:
    """Return {'host': str|None, 'session': str|None, 'cwd': str|None} for a Kitty window."""
    if window is None:
        return {'host': None, 'session': None, 'cwd': None}

    uv = getattr(window, 'user_vars', None) or {}
    host = (uv.get('shpool_host') or '').strip() or None
    session = (uv.get('shpool_session') or '').strip() or None
    cwd = (uv.get('remote_cwd') or '').strip() or None

    if not host:
        child = getattr(window, 'child', None)
        if child is not None:
            for attr in ('foreground_cmdline', 'cmdline'):
                cl = getattr(child, attr, None)
                if cl:
                    p_host, p_sess = _extract_host_from_ssh_cmdline(list(cl))
                    if p_host:
                        host = p_host
                        if not session and p_sess:
                            session = p_sess
                        break
        if not host:
            cl = getattr(window, 'cmdline', None)
            if cl:
                p_host, p_sess = _extract_host_from_ssh_cmdline(list(cl))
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

    # Keep local workspace panes normalized to host='local' even if a shell
    # originally started over SSH emits its prior KITTY_SSH_HOST on prompt.
    ws_meta = get_workspace_for_window(window)
    if ws_meta and is_local_host(ws_meta.get('host')):
        host = LOCAL_HOST_ALIAS

    return {'host': host, 'session': session, 'cwd': cwd}


# --- Remote shpool session & SSH ControlMaster helpers ---

def is_control_master_alive(host: str) -> bool:
    """Pure local check against the existing SSH ControlMaster socket (zero network I/O)."""
    if is_local_host(host):
        return bool(find_local_shpool())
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


def _parse_zmx_list_output(stdout: str) -> list[tuple[str, str]]:
    """Parse `zmx list` lines into [(name, 'attached'|'detached'), ...]."""
    sessions: list[tuple[str, str]] = []
    for line in stdout.splitlines():
        s = line.strip()
        if not s or s.startswith('no sessions found'):
            continue
        kv: dict[str, str] = {}
        for tok in s.split():
            if '=' in tok:
                k, v = tok.split('=', 1)
                kv[k] = v
        name = kv.get('name', '').strip()
        if not name:
            continue
        clients = 0
        with suppress(ValueError):
            clients = int(kv.get('clients', '0'))
        status = 'attached' if clients > 0 else 'detached'
        sessions.append((name, status))
    return sessions


def list_remote_sessions(host: str, timeout: float = 0.8) -> list[tuple[str, str]]:
    """Return [(name, status), ...] from local or remote `zmx list`."""
    if not host:
        return []
    if is_local_host(host):
        zmx_bin = find_local_zmx()
        if not zmx_bin:
            return []
        try:
            res = subprocess.run(
                [zmx_bin, 'list'],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=_local_zmx_env(),
                check=False,
            )
            if res.returncode != 0:
                return []
            return _parse_zmx_list_output(res.stdout)
        except Exception:
            return []
    if not is_control_master_alive(host):
        return []
    try:
        res = subprocess.run(
            [
                SSH_BIN,
                '-n',
                '-T',
                '-o', 'ControlMaster=no',
                '-o', 'BatchMode=yes',
                '-o', 'ConnectTimeout=1',
                host,
                'sh -c \'export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"; for b in "$(command -v zmx 2>/dev/null)" "$HOME/.local/bin/zmx" "$HOME/.cargo/bin/zmx" /opt/homebrew/bin/zmx /usr/local/bin/zmx /usr/bin/zmx; do [ -x "$b" ] && exec "$b" list; done\' 2>/dev/null',
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if res.returncode != 0:
            return []
        return _parse_zmx_list_output(res.stdout)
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
    clean = [s.strip() for s in sessions if s and s.strip()]
    if not host or not clean:
        return (True, '')
    if is_local_host(host):
        zmx_bin = find_local_zmx()
        if not zmx_bin:
            return (False, 'zmx not found')
        try:
            res = subprocess.run(
                [zmx_bin, 'kill', '--force', *clean],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=_local_zmx_env(),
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
                'for b in "$(command -v zmx 2>/dev/null)" "$HOME/.local/bin/zmx" "$HOME/.cargo/bin/zmx" /opt/homebrew/bin/zmx /usr/local/bin/zmx /usr/bin/zmx; do '
                '[ -x "$b" ] && exec "$b" kill --force "$@"; done; echo "zmx not found" >&2; exit 127\' _ ' + quoted,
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
    if ('not found' in err.lower() or 'no session' in err.lower()) and 'zmx not found' not in err.lower():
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
        if not host or is_local_host(host):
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
                    try:
                        os.unlink(full)
                        closed.append(entry)
                    except OSError:
                        pass
    except OSError:
        pass
    clear_ws_owners_cache()
    return closed
