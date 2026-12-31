"""Single source of truth for Kitty-side workspace and pane identity registries.

Security & lifecycle model (P0-2 / P0-3 / C-1..C-6):
  - Trusted pane identity lives here, keyed by Kitty `window.id`, populated at
    Kitty launch time or derived from Kitty's immutable `child.argv` (never from
    OSC-writable `user_vars` or live pre-exec `child.cmdline`).
  - Negative caching (`unmanaged_panes`) is applied ONLY when `child.argv` was
    actually present and non-empty so pre-exec windows are never misclassified.
  - Store state migrates safely across `importlib.reload` via `_migrate_store()`.
  - Registry snapshot writes are coalesced with a dirty flag + start token and
    suppressed once Kitty enters `on_quit`.
"""

from __future__ import annotations

from contextlib import suppress
import os
import re
import secrets
import socket
import threading
import time
from typing import Any

from . import json_store
from . import paths
from . import ssh_util

LOCAL_SESSION_KEY = '__local__'

RESERVED_IDENTITY_VARS: frozenset[str] = frozenset((
    'shpool_host',
    'shpool_session',
    'shpool_ws_id',
    'shpool_ws_name',
    'shpool_reattach_placeholder',
    'kmux_ctl_host',
    'kmux_wait_token',
))

CONTROL_SIGNAL_VARS: frozenset[str] = frozenset((
    'kmux_reconnect_host',
    'shpool_reattach',
    'shpool_taken_over',
    'kmux_pane_session',
))

FORBIDDEN_USER_VARS: frozenset[str] = (
    RESERVED_IDENTITY_VARS
    | CONTROL_SIGNAL_VARS
    | frozenset(('open_url', 'kmux_aux_pane', 'kmux_aux_role'))
)

ALLOWED_CTL_SET_VAR_KEYS: frozenset[str] = frozenset((
    'tab_badge',
    'pin_badge',
    'pin_icon',
    'notify_priority',
    'notify_suppress',
    'notify_always',
    'tab_name',
    'remote_cwd',
))

REGISTRY_SNAPSHOT_MAX_AGE_SECS = 60.0
REGISTRY_HEARTBEAT_SECS = 25.0

SESSION_COLOR_POOL: tuple[str, ...] = (
    'blue',
    'mauve',
    'green',
    'peach',
    'pink',
    'lavender',
    'maroon',
)


def is_ctl_writable_var(key: str) -> bool:
    """Unified policy: return True iff `key` may be mutated by `kmux-ctl set-var`."""
    k = (key or '').strip()
    return bool(k and k in ALLOWED_CTL_SET_VAR_KEYS and k not in FORBIDDEN_USER_VARS)


class _RegistryStore:
    """Process-lifetime state container migrated safely across `importlib.reload`."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        client_host = re.sub(r'[^A-Za-z0-9._-]', '', socket.gethostname().split('.', 1)[0]) or 'client'
        self.client_host: str = client_host
        self.client_id: str = f'{client_host}-{os.getpid()}-{secrets.token_hex(3)}'
        self.session_token: str = secrets.token_hex(6)

        self.workspaces: dict[tuple[int, str], dict[str, Any]] = {}
        self.panes: dict[int, dict[str, Any]] = {}
        self.unmanaged_panes: set[int] = set()
        self.closed_panes: set[int] = set()
        self.ws_owners_cache: dict[str, tuple[dict[str, dict[str, Any]], float]] = {}
        self.ws_owners_version: int = 0
        self.last_active_tab: dict[tuple[int, str], int] = {}
        self.session_colors: dict[str, str] = {}
        self.session_colors_mtime: float = -1.0
        self.session_orders: dict[int, list[str]] = {}
        self.session_orders_loaded: bool = False
        self.attaching: set[tuple[str, str]] = set()
        self.recovering_hosts: set[str] = set()
        self.snapshot_enabled: bool = True
        self.snapshot_dirty: bool = True
        self.snapshot_last_write: float = 0.0
        self.quitting: bool = False


def _migrate_store(prev: Any) -> _RegistryStore:
    """Construct a fresh `_RegistryStore` and copy all known attributes from `prev` (C-3 / D-8)."""
    fresh = _RegistryStore()
    if prev is None or not hasattr(prev, '__dict__'):
        return fresh
    prev_lock = getattr(prev, 'lock', None)
    if prev_lock is not None and hasattr(prev_lock, '__enter__'):
        with prev_lock:
            for k in list(fresh.__dict__.keys()):
                if k in prev.__dict__:
                    setattr(fresh, k, prev.__dict__[k])
    else:
        for k in list(fresh.__dict__.keys()):
            if k in prev.__dict__:
                setattr(fresh, k, prev.__dict__[k])
    return fresh


_STORE: _RegistryStore = _migrate_store(globals().get('_STORE'))
_LOCK = _STORE.lock


def get_client_identity() -> tuple[str, str]:
    """Return the stable `(client_id, short_owner_host)` for this Kitty process."""
    return (_STORE.client_id, _STORE.client_host)


def get_session_token() -> str:
    return _STORE.session_token


def mark_quitting() -> None:
    """Prevent subsequent `on_close` callbacks during shutdown from recreating snapshot files."""
    with _LOCK:
        _STORE.quitting = True
        _STORE.snapshot_dirty = False
    cleanup_registry_snapshot()


def is_quitting() -> bool:
    """Return True once Kitty shutdown has started (`mark_quitting()` was called)."""
    with _LOCK:
        return bool(_STORE.quitting)


# --- Registry snapshot for out-of-process TUIs (kmux.py) ---

def get_registry_snapshot_path(kitty_pid: int | None = None) -> str:
    return paths.registry_snapshot_path(kitty_pid)


def gc_stale_registry_snapshots() -> int:
    """Remove leftover ``registry-<dead_pid>.json`` files from exited Kitty processes (D-8)."""
    return paths.gc_dead_pid_files('registry-', '.json')


def _mark_snapshot_dirty_locked() -> None:
    if not _STORE.quitting:
        _STORE.snapshot_dirty = True


def flush_registry_snapshot(
    *,
    force: bool = False,
    kitty_pid: int | None = None,
    heartbeat_secs: float = REGISTRY_HEARTBEAT_SECS,
) -> bool:
    """Atomically write Kitty's authoritative registry snapshot if dirty, forced, or due for heartbeat."""
    now = time.time()
    with _LOCK:
        if not _STORE.snapshot_enabled or _STORE.quitting:
            return False
        heartbeat_due = (
            heartbeat_secs > 0
            and (_STORE.snapshot_last_write <= 0 or (now - _STORE.snapshot_last_write) >= heartbeat_secs)
        )
        if not force and not _STORE.snapshot_dirty and not heartbeat_due:
            return True
        ws_rows = [
            {
                'os_wid': int(m['os_wid']),
                'session_name': str(m.get('session_name') or ''),
                'host': str(m.get('host') or ''),
                'ws_id': str(m.get('ws_id') or ''),
                'ws_name': str(m.get('ws_name') or m.get('ws_id') or ''),
                'detached': bool(m.get('detached')),
                'taken_over_by': str(m.get('taken_over_by') or ''),
            }
            for m in _STORE.workspaces.values()
        ]
        pane_rows = {
            str(wid): {
                'host': str(p.get('host') or ''),
                'session': str(p.get('session') or ''),
                'ws_id': str(p.get('ws_id') or ''),
                'ws_name': str(p.get('ws_name') or ''),
                'is_placeholder': bool(p.get('is_placeholder')),
                'ctl_host': str(p.get('ctl_host') or ''),
            }
            for wid, p in _STORE.panes.items()
        }
        token = _STORE.session_token
        _STORE.snapshot_dirty = False

    payload = {
        'version': 1,
        'kitty_pid': int(kitty_pid) if kitty_pid is not None else os.getpid(),
        'session_token': token,
        'updated_at': now,
        'workspaces': ws_rows,
        'panes': pane_rows,
    }
    ok = json_store.atomic_write_json(
        get_registry_snapshot_path(kitty_pid),
        payload,
        separators=(',', ':'),
    )
    if ok:
        with _LOCK:
            _STORE.snapshot_last_write = now
    else:
        with _LOCK:
            if not _STORE.quitting:
                _STORE.snapshot_dirty = True
    return ok


def write_registry_snapshot(kitty_pid: int | None = None) -> bool:
    """Force-flush the registry snapshot immediately."""
    return flush_registry_snapshot(force=True, kitty_pid=kitty_pid)


def read_registry_snapshot(
    kitty_pid: int | None = None,
    *,
    path: str | None = None,
    expected_token: str | None = None,
    max_age_secs: float = REGISTRY_SNAPSHOT_MAX_AGE_SECS,
) -> dict[str, Any] | None:
    """Read and validate freshness, PID, and optional session_token of Kitty's registry snapshot."""
    target = path or (get_registry_snapshot_path(kitty_pid) if kitty_pid is not None else '')
    if not target:
        return None
    data = json_store.read_json(target)
    if not isinstance(data, dict):
        return None
    if kitty_pid is not None and data.get('kitty_pid') != int(kitty_pid):
        return None
    if expected_token:
        tok = data.get('session_token')
        if not isinstance(tok, str) or tok != expected_token:
            return None
    if not isinstance(data.get('panes'), dict) or not isinstance(data.get('workspaces'), list):
        return None
    updated_at = data.get('updated_at')
    if isinstance(updated_at, bool) or not isinstance(updated_at, (int, float)):
        return None
    if max_age_secs > 0 and (time.time() - float(updated_at)) > max_age_secs:
        return None
    return data


def cleanup_registry_snapshot(kitty_pid: int | None = None) -> None:
    with suppress(OSError):
        p = get_registry_snapshot_path(kitty_pid)
        if os.path.exists(p):
            os.unlink(p)


# --- Session naming & key helpers ---

def make_kitty_session_name(host: str, ws_id: str) -> str:
    return f'{(host or "").strip()}:{(ws_id or "").strip()}'


def canonical_session_key(
    session_name: str | None,
    workspace_sessions: set[str] | frozenset[str] | None = None,
) -> str:
    sn = (session_name or '').strip()
    if not sn or sn == LOCAL_SESSION_KEY:
        return LOCAL_SESSION_KEY
    if workspace_sessions is not None:
        return sn if sn in workspace_sessions else LOCAL_SESSION_KEY
    with _LOCK:
        for (_ow, ws_sn) in _STORE.workspaces:
            if ws_sn == sn:
                return sn
    return LOCAL_SESSION_KEY


def os_window_id_for_window(window: Any) -> int | None:
    if window is None:
        return None
    os_wid = getattr(window, 'os_window_id', None)
    if os_wid is not None:
        return int(os_wid)
    tabref = getattr(window, 'tabref', None)
    if callable(tabref):
        with suppress(Exception):
            tab = tabref()
            if tab is not None:
                t_owid = getattr(tab, 'os_window_id', None)
                if t_owid is not None:
                    return int(t_owid)
                tm_ref = getattr(tab, 'tab_manager_ref', None)
                tm = tm_ref() if callable(tm_ref) else None
                if tm is not None:
                    m_owid = getattr(tm, 'os_window_id', None)
                    if m_owid is not None:
                        return int(m_owid)
    return None


# --- Trusted pane identity registry ---

def register_pane(
    window_id: int,
    *,
    host: str = '',
    session: str = '',
    ws_id: str = '',
    ws_name: str = '',
    is_placeholder: bool = False,
    ctl_host: str = '',
    wait_token: str = '',
    pane_token: str = '',
    aux: bool = False,
    aux_role: str = '',
    exec_cmd: str = '',
    pane_title: str = '',
) -> dict[str, Any]:
    """Register or update trusted identity for Kitty `window_id`."""
    wid = int(window_id)
    h = (host or '').strip()
    if h and not ssh_util.is_local_host(h) and not ssh_util.is_valid_host(h):
        h = ''
    ch = (ctl_host or '').strip()
    if ch and not ssh_util.is_local_host(ch) and not ssh_util.is_valid_host(ch):
        ch = ''
    rec = {
        'window_id': wid,
        'host': h,
        'session': (session or '').strip(),
        'ws_id': (ws_id or '').strip(),
        'ws_name': (ws_name or '').strip(),
        'is_placeholder': bool(is_placeholder),
        'ctl_host': ch,
        'wait_token': (wait_token or '').strip(),
        'pane_token': (pane_token or '').strip(),
        'aux': bool(aux),
        'aux_role': (aux_role or '').strip(),
        'exec_cmd': (exec_cmd or '').strip(),
        'pane_title': (pane_title or '').strip(),
    }
    with _LOCK:
        _STORE.unmanaged_panes.discard(wid)
        _STORE.closed_panes.discard(wid)
        _STORE.panes[wid] = rec
        _mark_snapshot_dirty_locked()
        return dict(rec)


def find_pane_by_token(pane_token: str) -> dict[str, Any] | None:
    """Find a registered ephemeral pane by its unique ``KMUX_PANE_TOKEN``."""
    tok = (pane_token or '').strip()
    if not tok:
        return None
    with _LOCK:
        for rec in _STORE.panes.values():
            if rec.get('pane_token') == tok:
                return dict(rec)
    return None


def find_pane_by_session(session: str) -> dict[str, Any] | None:
    """Find a registered pane by its ``zmx`` session name."""
    sess = (session or '').strip()
    if not sess:
        return None
    with _LOCK:
        for rec in _STORE.panes.values():
            if rec.get('session') == sess:
                return dict(rec)
    return None


def clear_pane_aux(window_id: int | None) -> None:
    """Clear auxiliary pane flags on a registered pane (e.g. when promoting an overlay)."""
    if window_id is None:
        return
    wid = int(window_id)
    with _LOCK:
        rec = _STORE.panes.get(wid)
        if rec is not None and (rec.get('aux') or rec.get('aux_role')):
            rec['aux'] = False
            rec['aux_role'] = ''
            _mark_snapshot_dirty_locked()


def update_pane_session(window_id: int, session: str) -> dict[str, Any] | None:
    """Update only the zmx session name on an existing registered pane (preserving ws_id/ws_name)."""
    wid = int(window_id)
    sess = (session or '').strip()
    if not sess:
        return None
    with _LOCK:
        rec = _STORE.panes.get(wid)
        if rec is None:
            return None
        rec['session'] = sess
        _mark_snapshot_dirty_locked()
        return dict(rec)


def update_pane_workspace(
    window_id: int,
    *,
    ws_id: str = '',
    ws_name: str = '',
    host: str | None = None,
    session: str | None = None,
) -> None:
    wid = int(window_id)
    with _LOCK:
        _STORE.unmanaged_panes.discard(wid)
        _STORE.closed_panes.discard(wid)
        rec = _STORE.panes.get(wid)
        if rec is None:
            rec = {
                'window_id': wid,
                'host': (host or '').strip(),
                'session': (session or '').strip(),
                'ws_id': (ws_id or '').strip(),
                'ws_name': (ws_name or '').strip(),
                'is_placeholder': False,
                'ctl_host': '',
                'wait_token': '',
            }
            _STORE.panes[wid] = rec
        else:
            rec['ws_id'] = (ws_id or '').strip()
            rec['ws_name'] = (ws_name or '').strip()
            if host is not None:
                rec['host'] = host.strip()
            if session is not None:
                rec['session'] = session.strip()
        _mark_snapshot_dirty_locked()


def transfer_panes_workspace(
    windows: list[Any],
    *,
    dst_host: str = '',
    dst_ws_id: str = '',
    dst_ws_name: str = '',
    dst_session_name: str = '',
    tab: Any = None,
) -> None:
    """Atomically re-key moved panes' registry identity, Kitty session names, and user_vars (B1-2/C-6)."""
    new_sn = '' if dst_session_name == LOCAL_SESSION_KEY else (dst_session_name or '').strip()
    if tab is not None:
        if (getattr(tab, 'created_in_session_name', None) or '') != new_sn:
            with suppress(Exception):
                tab.created_in_session_name = new_sn

    with _LOCK:
        for w in windows:
            if getattr(w, 'destroyed', False):
                continue
            wid = getattr(w, 'id', None)
            if (getattr(w, 'created_in_session_name', None) or '') != new_sn:
                with suppress(Exception):
                    w.created_in_session_name = new_sn

            ident = resolve_pane_identity(w) if wid is not None else None
            eff_host = (dst_host or (ident.get('host') if ident else '') or '').strip()
            eff_sess = ((ident.get('session') if ident else '') or '').strip()
            if wid is not None:
                iwid = int(wid)
                prev = _STORE.panes.get(iwid) or {}
                eff_ws_id = (dst_ws_id or '').strip()
                eff_ctl_host = prev.get('ctl_host', '')
                eff_wait_tok = prev.get('wait_token', '')
                eff_pane_tok = prev.get('pane_token', '')
                eff_aux = bool(prev.get('aux', ident.get('aux', False) if ident else False))
                eff_aux_role = str(prev.get('aux_role') or (ident.get('aux_role') if ident else '') or '').strip()
                eff_exec_cmd = str(prev.get('exec_cmd') or (ident.get('exec_cmd') if ident else '') or '').strip()
                eff_pane_title = str(prev.get('pane_title') or (ident.get('pane_title') if ident else '') or '').strip()
                eff_placeholder = bool(prev.get('is_placeholder', ident.get('is_placeholder', False) if ident else False))
                # Do NOT write empty identity records for plain local windows (C-6)
                if not (eff_host or eff_sess or eff_ws_id or eff_ctl_host or eff_wait_tok or eff_pane_tok or eff_placeholder):
                    _STORE.panes.pop(iwid, None)
                else:
                    _STORE.unmanaged_panes.discard(iwid)
                    _STORE.closed_panes.discard(iwid)
                    _STORE.panes[iwid] = {
                        'window_id': iwid,
                        'host': eff_host,
                        'session': eff_sess,
                        'ws_id': eff_ws_id,
                        'ws_name': (dst_ws_name or eff_ws_id).strip() if eff_ws_id else '',
                        'is_placeholder': eff_placeholder,
                        'ctl_host': eff_ctl_host,
                        'wait_token': eff_wait_tok,
                        'pane_token': eff_pane_tok,
                        'aux': eff_aux,
                        'aux_role': eff_aux_role,
                        'exec_cmd': eff_exec_cmd,
                        'pane_title': eff_pane_title,
                    }

            uv_w = getattr(w, 'user_vars', None)
            if isinstance(uv_w, dict):
                if eff_host:
                    uv_w['shpool_host'] = eff_host
                if dst_ws_id:
                    uv_w['shpool_ws_id'] = dst_ws_id
                    uv_w['shpool_ws_name'] = dst_ws_name or dst_ws_id
                else:
                    uv_w.pop('shpool_ws_id', None)
                    uv_w.pop('shpool_ws_name', None)
        _mark_snapshot_dirty_locked()


def get_pane_identity(window_id: int | None) -> dict[str, Any] | None:
    if window_id is None:
        return None
    with _LOCK:
        rec = _STORE.panes.get(int(window_id))
        return dict(rec) if rec is not None else None


def unregister_pane(window_id: int | None) -> None:
    if window_id is None:
        return
    wid = int(window_id)
    with _LOCK:
        _STORE.unmanaged_panes.discard(wid)
        if len(_STORE.closed_panes) > 1024:
            _STORE.closed_panes.clear()
        _STORE.closed_panes.add(wid)
        if _STORE.panes.pop(wid, None) is not None:
            _mark_snapshot_dirty_locked()


def prune_dead_panes(boss: Any) -> int:
    """Remove stale pane records whose window no longer exists in `boss`."""
    if boss is None:
        return 0
    wmap = getattr(boss, 'window_id_map', None)
    live_ids: set[int] = set()
    if isinstance(wmap, dict):
        for wid, w in list(wmap.items()):
            if w is not None and not getattr(w, 'destroyed', False):
                live_ids.add(int(wid))
    for tm in getattr(boss, 'all_tab_managers', ()) or ():
        for t in getattr(tm, 'tabs', ()) or ():
            for w in getattr(t, 'windows', ()) or ():
                wid = getattr(w, 'id', None)
                if wid is not None and not getattr(w, 'destroyed', False):
                    if not isinstance(wmap, dict) or int(wid) in wmap:
                        live_ids.add(int(wid))
    removed = 0
    with _LOCK:
        stale_panes = [wid for wid in _STORE.panes if wid not in live_ids]
        for wid in stale_panes:
            _STORE.panes.pop(wid, None)
            _STORE.closed_panes.add(wid)
            removed += 1
        stale_unmanaged = [wid for wid in _STORE.unmanaged_panes if wid not in live_ids]
        for wid in stale_unmanaged:
            _STORE.unmanaged_panes.discard(wid)
        if len(_STORE.closed_panes) > 1024:
            _STORE.closed_panes.clear()
        if removed:
            _mark_snapshot_dirty_locked()
    return removed


def resolve_pane_identity(window: Any, *, register: bool = True) -> dict[str, Any] | None:
    """Resolve trusted pane identity for `window` from registry or immutable `child.argv`.

    Negative-caches ONLY when `get_window_launch_argv(window)` returned a
    non-empty argv (never negative-caches pre-exec / unpopulated children, C-1).
    Never mutates `_STORE.panes` / `_STORE.unmanaged_panes` when `register=False`,
    when `window.destroyed` is True, or after `unregister_pane(window.id)`.
    """
    if window is None:
        return None
    wid = getattr(window, 'id', None)
    is_closed = False
    if wid is not None:
        iwid = int(wid)
        with _LOCK:
            existing = _STORE.panes.get(iwid)
            if existing is not None:
                return dict(existing)
            if iwid in _STORE.unmanaged_panes:
                return None
            is_closed = iwid in _STORE.closed_panes

    from . import remote_context
    launch_argv = remote_context.get_window_launch_argv(window)
    if not launch_argv:
        # Child argv not populated yet; do NOT negative-cache
        return None
    can_mutate = register and (wid is not None) and (not getattr(window, 'destroyed', False)) and (not is_closed)
    derived = remote_context.extract_identity_from_cmdline(launch_argv)
    if derived is not None:
        if can_mutate:
            return register_pane(
                int(wid),
                host=derived.get('host') or '',
                session=derived.get('session') or '',
                ws_id=derived.get('ws_id') or '',
                ws_name=derived.get('ws_name') or '',
                is_placeholder=bool(derived.get('is_placeholder')),
                exec_cmd=derived.get('exec_cmd') or '',
            )
        return derived
    if can_mutate:
        with _LOCK:
            _STORE.unmanaged_panes.add(int(wid))
    return None


def register_tabs_panes(
    tabs: list[Any],
    *,
    host: str,
    ws_id: str,
    ws_name: str,
    is_placeholder: bool = False,
    ws_data: dict[str, Any] | None = None,
) -> None:
    """Register all live windows in `tabs` into the trusted pane registry."""
    from . import remote_context
    pane_meta_by_sess: dict[str, dict[str, Any]] = {}
    if isinstance(ws_data, dict):
        for t_rec in ws_data.get('tabs') or ():
            if not isinstance(t_rec, dict):
                continue
            for p_rec in t_rec.get('panes') or ():
                if not isinstance(p_rec, dict):
                    continue
                ps = str(p_rec.get('shpool_session') or '').strip()
                if ps:
                    pane_meta_by_sess[ps] = p_rec
    with _LOCK:
        for t in tabs:
            for w in getattr(t, 'windows', ()) or ():
                if getattr(w, 'destroyed', False):
                    continue
                wid = getattr(w, 'id', None)
                if wid is None:
                    continue
                derived = remote_context.extract_cmdline_identity(w) or {}
                uv = getattr(w, 'user_vars', None) or {}
                sess = (derived.get('session') or '').strip()
                if not sess and not is_placeholder:
                    sess = (uv.get('shpool_session') or '').strip()
                pmeta = pane_meta_by_sess.get(sess) or {}
                iwid = int(wid)
                _STORE.unmanaged_panes.discard(iwid)
                _STORE.closed_panes.discard(iwid)
                aux_flag = bool(pmeta.get('aux'))
                aux_role = str(pmeta.get('aux_role') or '').strip()
                _STORE.panes[iwid] = {
                    'window_id': iwid,
                    'host': (host or '').strip(),
                    'session': sess,
                    'ws_id': (ws_id or '').strip(),
                    'ws_name': (ws_name or ws_id or '').strip(),
                    'is_placeholder': bool(is_placeholder),
                    'ctl_host': '',
                    'wait_token': '',
                    'pane_token': '',
                    'aux': aux_flag,
                    'aux_role': aux_role,
                    'exec_cmd': str(pmeta.get('exec_cmd') or derived.get('exec_cmd') or '').strip(),
                    'pane_title': str(pmeta.get('title') or '').strip(),
                }
                if isinstance(uv, dict):
                    if aux_flag:
                        uv['kmux_aux_pane'] = '1'
                    if aux_role:
                        uv['kmux_aux_role'] = aux_role
        _mark_snapshot_dirty_locked()


def is_placeholder_window(window: Any) -> bool:
    ident = resolve_pane_identity(window)
    return bool(ident and ident.get('is_placeholder'))


def is_aux_window(window: Any) -> bool:
    """Return True if `window` is marked as an auxiliary split/overlay pane."""
    if window is None:
        return False
    uv = getattr(window, 'user_vars', None) or {}
    if uv.get('kmux_aux_pane') == '1':
        return True
    wid = getattr(window, 'id', None)
    if wid is not None:
        ident = get_pane_identity(wid)
        if ident and ident.get('aux'):
            return True
    return False


OVERLAY_PANEL_VARS: tuple[str, ...] = (
    'kmux_ephemeral_panel',
    'kmux_overlay_bar',
    'kmux_overlay_cols',
    'kmux_overlay_lines',
    'kmux_in_tab_overlay',
    'kmux_caller_wid',
    'kmux_return_os_wid',
    'hide_tab_bar',
)


def is_in_tab_overlay_window(window: Any) -> bool:
    """Return True if `window` is a whole-tab (`--in-tab`) overlay."""
    if window is None or getattr(window, 'destroyed', False):
        return False
    uv = getattr(window, 'user_vars', None) or {}
    return str(uv.get('kmux_in_tab_overlay') or '').strip() == '1'


def is_overlay_panel_window(window: Any) -> bool:
    """Return True if `window` is an in-process floating `os-panel` overlay."""
    if window is None or getattr(window, 'destroyed', False):
        return False
    uv = getattr(window, 'user_vars', None) or {}
    return str(uv.get('kmux_ephemeral_panel') or '').strip() == '1'


def is_transient_ui_overlay(window: Any, tab: Any = None) -> bool:
    """Return True for built-in transient UI overlays (copy mode, inline rename prompt)."""
    if window is None:
        return False
    wid = getattr(window, 'id', None)
    if tab is None and hasattr(window, 'tabref'):
        with suppress(Exception):
            tab = window.tabref()
    if tab is not None and wid is not None and getattr(tab, 'renaming_in_window', None) == wid:
        return True
    uv = getattr(window, 'user_vars', None) or {}
    if uv.get('kmux_aux_role') == 'link_picker':
        return True
    child = getattr(window, 'child', None)
    for seq in (getattr(child, 'argv', None), getattr(child, 'cmdline', None)):
        if not isinstance(seq, (list, tuple)):
            continue
        for tok in seq:
            if os.path.basename(str(tok)) in ('copy_mode.py', 'link_picker.py'):
                return True
    return False


def in_pane_overlay_parent(tab: Any, window: Any) -> Any:
    """Return the underlying base window when `window` is an in-pane `--type=overlay`, else None."""
    if window is None or getattr(window, 'destroyed', False):
        return None
    if hasattr(window, 'tabref'):
        with suppress(Exception):
            wtab = window.tabref()
            if wtab is not None:
                tab = wtab
    if tab is None:
        return None
    wlist = getattr(tab, 'windows', None)
    if wlist is None or not hasattr(wlist, 'windows_in_group_of'):
        return None
    try:
        g_wins = [w for w in wlist.windows_in_group_of(window) if not getattr(w, 'destroyed', False)]
    except Exception:
        return None
    if len(g_wins) <= 1:
        return None
    base = g_wins[0]
    if base is window or getattr(base, 'id', None) == getattr(window, 'id', None):
        return None
    return base


def is_in_pane_overlay_window(tab: Any, window: Any) -> bool:
    """Return True if `window` is a poppable in-pane `--type=overlay` stacked above another window."""
    if window is None or getattr(window, 'destroyed', False):
        return False
    if is_transient_ui_overlay(window, tab=tab):
        return False
    return in_pane_overlay_parent(tab, window) is not None


def is_overlay_window(window: Any, tab: Any = None) -> bool:
    """Return True if `window` is either a floating `os-panel` or an in-pane `--type=overlay`."""
    if window is None or getattr(window, 'destroyed', False):
        return False
    return is_overlay_panel_window(window) or is_in_pane_overlay_window(tab, window)


def find_overlay_caller(boss: Any, window: Any, tab: Any = None) -> tuple[Any, Any, Any] | None:
    """Resolve the originating `(tm, tab, caller_window)` for a floating or in-pane overlay."""
    if boss is None or window is None or getattr(window, 'destroyed', False):
        return None
    if tab is None and hasattr(window, 'tabref'):
        with suppress(Exception):
            tab = window.tabref()

    if is_overlay_panel_window(window):
        uv = getattr(window, 'user_vars', None) or {}
        wmap = getattr(boss, 'window_id_map', None) or {}
        raw_caller = str(uv.get('kmux_caller_wid') or '').strip()
        if raw_caller.isdigit():
            cwin = wmap.get(int(raw_caller))
            if cwin is not None and not getattr(cwin, 'destroyed', False) and not is_overlay_panel_window(cwin):
                ctab = cwin.tabref() if hasattr(cwin, 'tabref') else None
                cow = os_window_id_for_window(cwin)
                ctm = (getattr(boss, 'os_window_map', None) or {}).get(cow) if cow is not None else None
                if ctm is not None and ctab is not None:
                    return (ctm, ctab, cwin)
        raw_ret = str(uv.get('kmux_return_os_wid') or '').strip()
        if raw_ret.isdigit():
            ctm = (getattr(boss, 'os_window_map', None) or {}).get(int(raw_ret))
            if ctm is not None:
                ctab = getattr(ctm, 'active_tab', None)
                cwin = getattr(ctab, 'active_window', None) if ctab is not None else None
                if ctab is not None and cwin is not None and not is_overlay_panel_window(cwin):
                    return (ctm, ctab, cwin)
        for ctm in getattr(boss, 'all_tab_managers', ()) or ():
            ctab = getattr(ctm, 'active_tab', None)
            cwin = getattr(ctab, 'active_window', None) if ctab is not None else None
            if ctab is not None and cwin is not None and not is_overlay_panel_window(cwin):
                return (ctm, ctab, cwin)
        return None

    parent = in_pane_overlay_parent(tab, window)
    if parent is not None and tab is not None:
        ow = os_window_id_for_window(parent) or os_window_id_for_window(window)
        tm = (getattr(boss, 'os_window_map', None) or {}).get(ow) if ow is not None else None
        if tm is not None:
            return (tm, tab, parent)
    return None


def collect_overlay_tab_ids(boss: Any) -> tuple[set[int], set[int]]:
    """Return `(all_overlay_tab_ids, panel_overlay_tab_ids)` across all live tab managers."""
    all_overlay_tabs: set[int] = set()
    panel_overlay_tabs: set[int] = set()
    if boss is None:
        return (all_overlay_tabs, panel_overlay_tabs)
    wmap = getattr(boss, 'window_id_map', None) or {}
    for tm in getattr(boss, 'all_tab_managers', ()) or ():
        for t in getattr(tm, 'tabs', ()) or ():
            tid = getattr(t, 'id', None)
            wlist = getattr(t, 'windows', None)
            groups = getattr(wlist, 'groups', None) if wlist is not None else None
            if tid is not None and groups:
                for g in groups:
                    g_wins = [w for w in (getattr(g, 'windows', None) or ()) if not getattr(w, 'destroyed', False)]
                    if len(g_wins) > 1:
                        if any(not is_transient_ui_overlay(w, tab=t) for w in g_wins[1:]):
                            all_overlay_tabs.add(int(tid))
                            break
            for w in (wlist or ()):
                if not is_overlay_panel_window(w):
                    continue
                uv = getattr(w, 'user_vars', None) or {}
                raw_caller = str(uv.get('kmux_caller_wid') or '').strip()
                if raw_caller.isdigit():
                    cwin = wmap.get(int(raw_caller))
                    if cwin is not None and not getattr(cwin, 'destroyed', False):
                        ctab = cwin.tabref() if hasattr(cwin, 'tabref') else None
                        ctid = getattr(ctab, 'id', None) if ctab is not None else None
                        if ctid is not None:
                            all_overlay_tabs.add(int(ctid))
                            panel_overlay_tabs.add(int(ctid))
    return (all_overlay_tabs, panel_overlay_tabs)


def sanitize_reserved_user_var(window: Any, key: str) -> None:
    if window is None or (key not in RESERVED_IDENTITY_VARS and key not in CONTROL_SIGNAL_VARS):
        return
    uv = getattr(window, 'user_vars', None)
    if not isinstance(uv, dict):
        return
    if key in CONTROL_SIGNAL_VARS:
        uv.pop(key, None)
        return
    ident = resolve_pane_identity(window)
    expected: str | None = None
    if ident is not None:
        if key == 'shpool_host':
            expected = ident.get('host') or None
        elif key == 'shpool_session':
            expected = ident.get('session') or None
        elif key == 'shpool_ws_id':
            expected = ident.get('ws_id') or None
        elif key == 'shpool_ws_name':
            expected = ident.get('ws_name') or None
        elif key == 'shpool_reattach_placeholder':
            expected = '1' if ident.get('is_placeholder') else None
        elif key == 'kmux_ctl_host':
            expected = ident.get('ctl_host') or None
        elif key == 'kmux_wait_token':
            expected = ident.get('wait_token') or None
    if expected:
        uv[key] = expected
    else:
        uv.pop(key, None)


# --- Window & tab session names ---

def window_session_name(window: Any) -> str:
    if window is None:
        return ''
    sname = (getattr(window, 'created_in_session_name', None) or '').strip()
    if sname:
        return sname
    ident = resolve_pane_identity(window)
    if ident:
        h = (ident.get('host') or '').strip()
        ws_id = (ident.get('ws_id') or '').strip()
        if h and ws_id:
            return make_kitty_session_name(h, ws_id)
    return ''


def tab_session_name(tab: Any) -> str:
    if tab is None:
        return ''
    sname = (getattr(tab, 'active_session_name', None) or '').strip()
    if sname:
        return sname
    for w in getattr(tab, 'windows', ()) or ():
        if getattr(w, 'destroyed', False):
            continue
        ws = window_session_name(w)
        if ws:
            return ws
    return ''


def set_tab_session_name(tab: Any, session_name: str) -> None:
    if tab is None:
        return
    sn = (session_name or '').strip()
    if (getattr(tab, 'created_in_session_name', None) or '') != sn:
        with suppress(Exception):
            tab.created_in_session_name = sn
    for w in getattr(tab, 'windows', ()) or ():
        if getattr(w, 'destroyed', False):
            continue
        if (getattr(w, 'created_in_session_name', None) or '') != sn:
            with suppress(Exception):
                w.created_in_session_name = sn


# --- Workspace registry ---

def _resolve_key_locked(os_wid: int | None, session_name: str | None = None) -> tuple[int, str] | None:
    if os_wid is None:
        return None
    if session_name:
        key = (os_wid, session_name)
        return key if key in _STORE.workspaces else None
    matches = [k for k in _STORE.workspaces if k[0] == os_wid]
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
    rev: int = 0,
    detached: bool = False,
    detaching: bool = False,
    rebooted: bool = False,
    taken_over_by: str = '',
    session_name: str | None = None,
) -> str:
    sname = (session_name or '').strip() or make_kitty_session_name(host, ws_id)
    with _LOCK:
        for existing_key, existing_meta in _STORE.workspaces.items():
            if existing_key != (os_wid, sname) and existing_meta.get('host') == host and existing_meta.get('ws_id') == ws_id:
                return ''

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
            'rev': max(0, int(rev)),
            'detached': bool(detached),
            'detaching': bool(detaching),
            'rebooted': bool(rebooted),
            'taken_over_by': taken_over_by,
        }
        _STORE.workspaces[(os_wid, sname)] = entry
        if not detached and host and ws_id:
            prev_entry = _STORE.ws_owners_cache.get(host)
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
                _STORE.ws_owners_cache[host] = (prev_map, time.monotonic())
        _mark_snapshot_dirty_locked()
    return sname


def get_os_window_workspace(os_wid: int | None, session_name: str | None = None) -> dict[str, Any] | None:
    if os_wid is None:
        return None
    with _LOCK:
        key = _resolve_key_locked(os_wid, session_name)
        if key is None:
            return None
        meta = _STORE.workspaces.get(key)
        return dict(meta) if meta else None


def get_workspace_for_window(window: Any) -> dict[str, Any] | None:
    if window is None:
        return None
    os_wid = os_window_id_for_window(window)
    if os_wid is None:
        return None
    sname = window_session_name(window)
    ident = resolve_pane_identity(window)
    ident_host = (ident.get('host') or '').strip() if ident else ''
    ident_ws_id = (ident.get('ws_id') or '').strip() if ident else ''

    with _LOCK:
        if sname:
            meta = _STORE.workspaces.get((os_wid, sname))
            if meta is not None:
                if ident_host and ident_host != meta.get('host'):
                    return None
                if ident_ws_id and ident_ws_id != meta.get('ws_id'):
                    return None
                return dict(meta)

        if ident_host and ident_ws_id:
            for (ow, _sn), meta in _STORE.workspaces.items():
                if ow == os_wid and meta.get('host') == ident_host and meta.get('ws_id') == ident_ws_id:
                    return dict(meta)
    return None


def get_active_workspace_for_os_window(boss: Any, os_wid: int | None) -> dict[str, Any] | None:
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
            return None
    return get_os_window_workspace(os_wid)


def get_workspaces_in_os_window(os_wid: int | None) -> list[dict[str, Any]]:
    if os_wid is None:
        return []
    with _LOCK:
        return [dict(m) for (ow, _), m in _STORE.workspaces.items() if ow == os_wid]


def all_workspaces() -> dict[tuple[int, str], dict[str, Any]]:
    with _LOCK:
        return {k: dict(v) for k, v in _STORE.workspaces.items()}


def find_workspace(host: str, ws_id: str) -> tuple[int, str] | None:
    with _LOCK:
        for (os_wid, sname), meta in _STORE.workspaces.items():
            if meta.get('host') == host and meta.get('ws_id') == ws_id:
                return (os_wid, sname)
    return None


def mark_attaching(host: str, ws_id: str) -> bool:
    key = ((host or '').strip(), (ws_id or '').strip())
    if not key[0] or not key[1]:
        return False
    with _LOCK:
        if key in _STORE.attaching:
            return False
        _STORE.attaching.add(key)
        return True


def clear_attaching(host: str, ws_id: str) -> None:
    key = ((host or '').strip(), (ws_id or '').strip())
    with _LOCK:
        _STORE.attaching.discard(key)


def is_attaching(host: str, ws_id: str) -> bool:
    key = ((host or '').strip(), (ws_id or '').strip())
    with _LOCK:
        return key in _STORE.attaching


def mark_host_recovering(host: str) -> bool:
    h = (host or '').strip()
    if not h:
        return False
    with _LOCK:
        if h in _STORE.recovering_hosts:
            return False
        _STORE.recovering_hosts.add(h)
        return True


def clear_host_recovering(host: str) -> None:
    h = (host or '').strip()
    with _LOCK:
        _STORE.recovering_hosts.discard(h)


def is_host_recovering(host: str) -> bool:
    h = (host or '').strip()
    with _LOCK:
        return h in _STORE.recovering_hosts


def collect_live_workspace_panes(boss: Any) -> tuple[dict[tuple[str, str], int], dict[tuple[str, str], int]]:
    """Return ``(by_ws, by_session)`` OS window maps for live non-placeholder workspace panes.

    Includes panes restored by Kitty (e.g. ``restore_session_after_logout``) whose
    workspace has not yet been registered in ``_STORE.workspaces``. Uses read-only
    identity resolution so calling it does not mutate the pane registry.
    """
    by_ws: dict[tuple[str, str], int] = {}
    by_session: dict[tuple[str, str], int] = {}
    if boss is None:
        return (by_ws, by_session)
    for os_wid, tm in list((getattr(boss, 'os_window_map', None) or {}).items()):
        for t in getattr(tm, 'tabs', ()) or ():
            for w in getattr(t, 'windows', ()) or ():
                if getattr(w, 'destroyed', False):
                    continue
                ident = resolve_pane_identity(w, register=False)
                if not ident or ident.get('is_placeholder'):
                    continue
                h = (ident.get('host') or '').strip()
                sess = (ident.get('session') or '').strip()
                if not (h and sess):
                    continue
                iow = int(os_wid)
                by_session.setdefault((h, sess), iow)
                wid = (ident.get('ws_id') or '').strip()
                if wid:
                    by_ws.setdefault((h, wid), iow)
    return (by_ws, by_session)


def find_live_workspace_pane_os_wid(
    boss: Any,
    host: str,
    ws_id: str = '',
    *,
    sessions: Any = None,
) -> int | None:
    """Return the first OS window ID holding a live non-placeholder pane for ``(host, ws_id)`` or ``sessions``."""
    h = (host or '').strip()
    wid = (ws_id or '').strip()
    sess_set = {str(s).strip() for s in (sessions or ()) if str(s).strip()}
    if boss is None or not h or (not wid and not sess_set):
        return None
    by_ws, by_session = collect_live_workspace_panes(boss)
    if wid and (h, wid) in by_ws:
        return by_ws[(h, wid)]
    for sess in sess_set:
        if (h, sess) in by_session:
            return by_session[(h, sess)]
    return None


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
        meta = _STORE.workspaces.get(key) if key is not None else None
        if meta and meta.get('ws_name') != clean:
            meta['ws_name'] = clean
            for p in _STORE.panes.values():
                if p.get('host') == meta.get('host') and p.get('ws_id') == meta.get('ws_id'):
                    p['ws_name'] = clean
            _mark_snapshot_dirty_locked()
            return True
    return False


def allocate_next_pane_seq(os_wid: int, session_name: str | None = None) -> int:
    with _LOCK:
        key = _resolve_key_locked(os_wid, session_name)
        meta = _STORE.workspaces.get(key) if key is not None else None
        if not meta:
            return 1
        seq = max(1, int(meta.get('next_pane_seq') or 1))
        meta['next_pane_seq'] = seq + 1
        return seq


def update_workspace_rev(os_wid: int, rev: int, session_name: str | None = None) -> int:
    with _LOCK:
        key = _resolve_key_locked(os_wid, session_name)
        meta = _STORE.workspaces.get(key) if key is not None else None
        if not meta:
            return max(0, int(rev))
        new_rev = max(int(meta.get('rev') or 0), int(rev))
        meta['rev'] = new_rev
        return new_rev


def bump_workspace_rev(os_wid: int, session_name: str | None = None) -> int:
    with _LOCK:
        key = _resolve_key_locked(os_wid, session_name)
        meta = _STORE.workspaces.get(key) if key is not None else None
        if not meta:
            return 1
        new_rev = max(0, int(meta.get('rev') or 0)) + 1
        meta['rev'] = new_rev
        return new_rev


def mark_os_window_detached(
    os_wid: int,
    new_owner_host: str = '',
    session_name: str | None = None,
    *,
    rebooted: bool = False,
) -> None:
    with _LOCK:
        key = _resolve_key_locked(os_wid, session_name)
        meta = _STORE.workspaces.get(key) if key is not None else None
        if meta:
            meta['detached'] = True
            meta['detaching'] = False
            meta['rebooted'] = bool(rebooted)
            meta['taken_over_by'] = new_owner_host
            _mark_snapshot_dirty_locked()


def set_os_window_detaching(
    os_wid: int,
    detaching: bool,
    session_name: str | None = None,
) -> None:
    with _LOCK:
        if session_name is None:
            for (ow, _), meta in _STORE.workspaces.items():
                if ow == os_wid:
                    meta['detaching'] = bool(detaching)
            return
        meta = _STORE.workspaces.get((os_wid, session_name))
        if meta:
            meta['detaching'] = bool(detaching)


def mark_all_workspaces_detaching() -> None:
    with _LOCK:
        for meta in _STORE.workspaces.values():
            meta['detaching'] = True


def unregister_os_window_workspace(os_wid: int, session_name: str | None = None) -> None:
    with _LOCK:
        changed = False
        if session_name is not None:
            changed = _STORE.workspaces.pop((os_wid, session_name), None) is not None
        else:
            for k in [k for k in _STORE.workspaces if k[0] == os_wid]:
                _STORE.workspaces.pop(k, None)
                changed = True
        if changed:
            _mark_snapshot_dirty_locked()


def rekey_workspace_os_window(old_os_wid: int, new_os_wid: int, session_name: str) -> dict[str, Any] | None:
    with _LOCK:
        meta = _STORE.workspaces.pop((old_os_wid, session_name), None)
        if meta is None:
            return None
        meta['os_wid'] = new_os_wid
        _STORE.workspaces[(new_os_wid, session_name)] = meta
        _mark_snapshot_dirty_locked()
        return dict(meta)


# --- Last active tab per session ---

def record_session_active_tab(os_wid: int | None, session_name: str, tab_id: int | None) -> None:
    if os_wid is None or not session_name or tab_id is None:
        return
    with _LOCK:
        _STORE.last_active_tab[(os_wid, session_name)] = int(tab_id)


def get_session_active_tab(os_wid: int | None, session_name: str) -> int | None:
    if os_wid is None or not session_name:
        return None
    with _LOCK:
        return _STORE.last_active_tab.get((os_wid, session_name))


# --- WS_OWNERS cache ---

def feed_ws_owners(host: str, owners: dict[str, dict[str, Any]]) -> None:
    if not host or not isinstance(owners, dict):
        return
    with _LOCK:
        merged = dict(owners)
        prev_entry = _STORE.ws_owners_cache.get(host)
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
        _STORE.ws_owners_cache[host] = (merged, time.monotonic())
        _STORE.ws_owners_version += 1


def get_ws_owners(host: str) -> tuple[dict[str, dict[str, Any]] | None, float]:
    with _LOCK:
        entry = _STORE.ws_owners_cache.get(host)
        if entry is None:
            return (None, 0.0)
        return (dict(entry[0]), entry[1])


def clear_ws_owners_cache() -> None:
    with _LOCK:
        _STORE.ws_owners_cache.clear()
        _STORE.ws_owners_version += 1


# --- Session colors ---

def _load_session_colors_locked() -> None:
    colors_file = paths.session_colors_path()
    try:
        mtime = os.stat(colors_file).st_mtime
    except OSError:
        return
    if mtime == _STORE.session_colors_mtime:
        return
    data = json_store.read_json(colors_file)
    if isinstance(data, dict):
        cleaned = {
            str(k).strip(): str(v).strip().lower()
            for k, v in data.items()
            if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
        }
        _STORE.session_colors.clear()
        _STORE.session_colors.update(cleaned)
    _STORE.session_colors_mtime = mtime


def _save_session_colors_locked() -> None:
    colors_file = paths.session_colors_path()
    if json_store.atomic_write_json(colors_file, _STORE.session_colors, indent=2, sort_keys=True):
        with suppress(OSError):
            _STORE.session_colors_mtime = os.stat(colors_file).st_mtime


def get_session_color(session_name: str | None) -> str | None:
    sname = (session_name or '').strip()
    if not sname:
        return None
    with _LOCK:
        _load_session_colors_locked()
        return _STORE.session_colors.get(sname)


def get_or_assign_session_color(session_name: str | None) -> str:
    sname = (session_name or '').strip()
    if not sname:
        return 'teal'
    with _LOCK:
        _load_session_colors_locked()
        existing = _STORE.session_colors.get(sname)
        if existing:
            return existing
        active_snames = {sn for (_ow, sn) in _STORE.workspaces}
        used_active = {_STORE.session_colors[sn] for sn in active_snames if sn in _STORE.session_colors}
        used_all = set(_STORE.session_colors.values())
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
            chosen = SESSION_COLOR_POOL[len(_STORE.session_colors) % len(SESSION_COLOR_POOL)]
        _STORE.session_colors[sname] = chosen
        _save_session_colors_locked()
        return chosen


def set_session_color(session_name: str, color: str) -> str:
    sname = (session_name or '').strip()
    cname = (color or '').strip().lower()
    if not sname or not cname:
        return ''
    with _LOCK:
        _load_session_colors_locked()
        _STORE.session_colors[sname] = cname
        _save_session_colors_locked()
    return cname


def all_session_colors() -> dict[str, str]:
    with _LOCK:
        _load_session_colors_locked()
        return dict(_STORE.session_colors)


# --- Session orders ---

def _load_session_orders_locked() -> None:
    if _STORE.session_orders_loaded:
        return
    _STORE.session_orders_loaded = True
    data = json_store.read_json(paths.session_orders_path())
    if isinstance(data, dict):
        for k, v in data.items():
            if str(k).isdigit() and isinstance(v, list):
                _STORE.session_orders[int(k)] = [str(s) for s in v if s]


def _save_session_orders_locked() -> None:
    payload = {str(k): list(v) for k, v in _STORE.session_orders.items() if v}
    json_store.atomic_write_json(paths.session_orders_path(), payload, separators=(',', ':'))


def load_session_orders_disk() -> dict[int, list[str]]:
    out: dict[int, list[str]] = {}
    data = json_store.read_json(paths.session_orders_path())
    if isinstance(data, dict):
        for k, v in data.items():
            if str(k).isdigit() and isinstance(v, list):
                out[int(k)] = [str(s) for s in v if s]
    return out


def get_ordered_sessions_in_os_window(boss: Any, os_wid: int | None) -> list[str]:
    if os_wid is None:
        return []
    in_win = get_workspaces_in_os_window(os_wid)
    ws_snames = [m['session_name'] for m in in_win if m.get('session_name')]
    ws_set = set(ws_snames)
    has_local = False
    tm = (getattr(boss, 'os_window_map', None) or {}).get(os_wid) if boss is not None else None
    if tm is not None:
        for t in getattr(tm, 'tabs', ()) or ():
            if canonical_session_key(tab_session_name(t), ws_set) == LOCAL_SESSION_KEY:
                has_local = True
                break
    live_default: list[str] = ([LOCAL_SESSION_KEY] if has_local else []) + ws_snames
    live_set = set(live_default)
    with _LOCK:
        _load_session_orders_locked()
        saved = list(_STORE.session_orders.get(os_wid) or [])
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
        _STORE.session_orders[os_wid] = list(ordered)
        _save_session_orders_locked()
    return ordered


def reset_for_tests(*, disable_snapshots: bool = True) -> None:
    with _LOCK:
        _STORE.workspaces.clear()
        _STORE.panes.clear()
        _STORE.unmanaged_panes.clear()
        _STORE.closed_panes.clear()
        _STORE.ws_owners_cache.clear()
        _STORE.ws_owners_version = 0
        _STORE.last_active_tab.clear()
        _STORE.session_colors.clear()
        _STORE.session_colors_mtime = -1.0
        _STORE.session_orders.clear()
        _STORE.session_orders_loaded = False
        _STORE.attaching.clear()
        _STORE.recovering_hosts.clear()
        _STORE.snapshot_enabled = not disable_snapshots
        _STORE.snapshot_dirty = True
        _STORE.snapshot_last_write = 0.0
        _STORE.quitting = False
