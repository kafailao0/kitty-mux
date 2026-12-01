"""Single source of truth for Kitty-side workspace, pane identity, and control-nonce registries.

Security model (P0-2 / P0-3):
  - Terminal output can set arbitrary user vars via OSC 1337 SetUserVar.
  - Therefore `shpool_host`, `shpool_session`, `shpool_ws_id`, `shpool_ws_name`,
    `shpool_reattach_placeholder`, `kmux_ctl_host`, and `kmux_wait_token` are
    NEVER trusted as authority when mutated via OSC or untrusted `set_var`.
  - Trusted pane identity lives here, keyed by Kitty `window.id`, populated only
    at Kitty launch time or derived from Kitty's immutable `child.cmdline` /
    `window.cmdline`.
  - Control signals emitted by kitty-mux's own helpers (`ssh.py`, `reattach.py`)
    are authenticated by a per-window secret `KMUX_CTL_NONCE` passed via launch
    env and stripped by the helper before spawning `ssh`/`zmx`.
"""

from __future__ import annotations

from contextlib import suppress
import hmac
import os
import re
import secrets
import socket
import threading
import time
from typing import Any

from . import json_store
from . import ssh_util

LOCAL_SESSION_KEY = '__local__'

# User-var keys that carry identity/control semantics and must NOT be writable by
# terminal output (OSC 1337) or remote `kmux-ctl set-var`.
RESERVED_IDENTITY_VARS: frozenset[str] = frozenset((
    'shpool_host',
    'shpool_session',
    'shpool_ws_id',
    'shpool_ws_name',
    'shpool_reattach_placeholder',
    'kmux_ctl_host',
    'kmux_wait_token',
))

# Allow-list of user-var keys that remote `kmux-ctl set-var` is permitted to mutate.
ALLOWED_CTL_SET_VAR_KEYS: frozenset[str] = frozenset((
    'agent_status',
    'tab_badge',
    'pin_badge',
    'pin_icon',
    'notify_msg',
    'tab_name',
    'remote_cwd',
))

OPEN_WORKSPACES_FILE = os.path.expanduser('~/.local/state/kitty/open-workspaces.json')
SESSION_COLORS_FILE = os.path.expanduser('~/.local/state/kitty/session-colors.json')
SESSION_ORDERS_FILE = os.path.expanduser('~/.local/state/kitty/session-orders.json')

SESSION_COLOR_POOL: tuple[str, ...] = (
    'blue',
    'mauve',
    'green',
    'peach',
    'pink',
    'lavender',
    'maroon',
)


class _RegistryStore:
    """Process-lifetime state container preserved across `importlib.reload`."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        client_host = re.sub(r'[^A-Za-z0-9._-]', '', socket.gethostname().split('.', 1)[0]) or 'client'
        self.client_host: str = client_host
        self.client_id: str = f'{client_host}-{os.getpid()}-{secrets.token_hex(3)}'

        # (os_wid, session_name) -> workspace metadata dict
        self.workspaces: dict[tuple[int, str], dict[str, Any]] = {}
        # window_id -> trusted PaneIdentity dict
        self.panes: dict[int, dict[str, Any]] = {}
        # nonce -> {'host', 'ws_id', 'session', 'is_placeholder', 'window_id', 'created_at'}
        self.nonces: dict[str, dict[str, Any]] = {}
        # window_id -> nonce
        self.window_nonces: dict[int, str] = {}
        # host -> (owners_dict, monotonic_ts)
        self.ws_owners_cache: dict[str, tuple[dict[str, dict[str, Any]], float]] = {}
        self.ws_owners_version: int = 0
        # (os_wid, session_name) -> last active tab_id
        self.last_active_tab: dict[tuple[int, str], int] = {}
        # session_name -> color
        self.session_colors: dict[str, str] = {}
        self.session_colors_mtime: float = -1.0
        # os_wid -> ordered list of session keys
        self.session_orders: dict[int, list[str]] = {}
        self.session_orders_loaded: bool = False
        # In-flight attach guard: set of (host, ws_id) currently attaching
        self.attaching: set[tuple[str, str]] = set()


_STORE: _RegistryStore = globals().get('_STORE') or _RegistryStore()
_LOCK = _STORE.lock


def get_client_identity() -> tuple[str, str]:
    """Return the stable `(client_id, short_owner_host)` for this Kitty process."""
    return (_STORE.client_id, _STORE.client_host)


# --- Session naming & key helpers ---

def make_kitty_session_name(host: str, ws_id: str) -> str:
    """Deterministic native Kitty session name for a workspace."""
    return f'{(host or "").strip()}:{(ws_id or "").strip()}'


def canonical_session_key(session_name: str | None, workspace_sessions: set[str] | frozenset[str] | None = None) -> str:
    """Map any Kitty session name to either its workspace session name or `LOCAL_SESSION_KEY`.

    Any non-workspace session name (including `''`, `'last'`, or a startup session
    name) maps uniformly to `LOCAL_SESSION_KEY` (`'__local__'`).
    """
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
    """Resolve the OS window ID for a Kitty Window."""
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


# --- Control nonces (authenticates OSC control signals from ssh.py / reattach.py) ---

def issue_control_nonce(
    *,
    host: str = '',
    ws_id: str = '',
    session: str = '',
    is_placeholder: bool = False,
    window_id: int | None = None,
) -> str:
    """Issue a per-window cryptographic nonce passed via `--env=KMUX_CTL_NONCE=...`."""
    nonce = secrets.token_hex(16)
    rec = {
        'host': (host or '').strip(),
        'ws_id': (ws_id or '').strip(),
        'session': (session or '').strip(),
        'is_placeholder': bool(is_placeholder),
        'window_id': int(window_id) if window_id is not None else None,
        'created_at': time.monotonic(),
    }
    with _LOCK:
        _STORE.nonces[nonce] = rec
        if window_id is not None:
            old = _STORE.window_nonces.get(int(window_id))
            if old and old != nonce:
                _STORE.nonces.pop(old, None)
            _STORE.window_nonces[int(window_id)] = nonce
        # Cap orphaned nonces (e.g. if a launch failed before binding)
        if len(_STORE.nonces) > 2048:
            cutoff = time.monotonic() - 3600.0
            stale = [
                k for k, v in _STORE.nonces.items()
                if v.get('window_id') is None and float(v.get('created_at') or 0.0) < cutoff
            ]
            for k in stale:
                _STORE.nonces.pop(k, None)
    return nonce


def bind_nonce_to_window(nonce: str, window_id: int) -> None:
    """Bind a pre-issued launch nonce to its created Kitty `window.id`."""
    if not nonce or window_id is None:
        return
    wid = int(window_id)
    with _LOCK:
        rec = _STORE.nonces.get(nonce)
        if rec is None:
            return
        old = _STORE.window_nonces.get(wid)
        if old and old != nonce:
            _STORE.nonces.pop(old, None)
        rec['window_id'] = wid
        _STORE.window_nonces[wid] = nonce


def verify_control_nonce(
    window_id: int | None,
    raw_value: str,
    *,
    require_placeholder: bool | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Verify a `<nonce>:<payload>` control signal emitted by `window_id`.

    Returns `(nonce_record_copy, payload)` on success, or `(None, '')` if invalid.
    """
    if window_id is None or not isinstance(raw_value, str) or ':' not in raw_value:
        return (None, '')
    provided_nonce, payload = raw_value.split(':', 1)
    provided_nonce = provided_nonce.strip()
    if len(provided_nonce) < 16:
        return (None, '')
    wid = int(window_id)
    with _LOCK:
        bound_nonce = _STORE.window_nonces.get(wid)
        if bound_nonce is not None:
            if not hmac.compare_digest(provided_nonce, bound_nonce):
                return (None, '')
            rec = _STORE.nonces.get(bound_nonce)
        else:
            # First signal from a window launched with a pre-issued nonce before
            # explicit window_id binding (e.g. via session text); claim it once.
            rec = _STORE.nonces.get(provided_nonce)
            if rec is None or rec.get('window_id') is not None:
                return (None, '')
            rec['window_id'] = wid
            _STORE.window_nonces[wid] = provided_nonce
        if rec is None:
            return (None, '')
        if require_placeholder is not None and bool(rec.get('is_placeholder')) != bool(require_placeholder):
            return (None, '')
        return (dict(rec), payload)


# --- Trusted pane identity registry ---

def register_pane(
    window_id: int,
    *,
    host: str = '',
    session: str = '',
    ws_id: str = '',
    ws_name: str = '',
    is_placeholder: bool = False,
    nonce: str = '',
) -> dict[str, Any]:
    """Register or update trusted identity for Kitty `window_id`."""
    wid = int(window_id)
    h = (host or '').strip()
    if h and not ssh_util.is_local_host(h) and not ssh_util.is_valid_host(h):
        h = ''
    rec = {
        'window_id': wid,
        'host': h,
        'session': (session or '').strip(),
        'ws_id': (ws_id or '').strip(),
        'ws_name': (ws_name or '').strip(),
        'is_placeholder': bool(is_placeholder),
    }
    with _LOCK:
        _STORE.panes[wid] = rec
        if nonce:
            bind_nonce_to_window(nonce, wid)
        return dict(rec)


def update_pane_workspace(
    window_id: int,
    *,
    ws_id: str = '',
    ws_name: str = '',
    host: str | None = None,
    session: str | None = None,
) -> None:
    """Update a registered pane's workspace membership (e.g. after tab transfer)."""
    wid = int(window_id)
    with _LOCK:
        rec = _STORE.panes.get(wid)
        if rec is None:
            rec = {
                'window_id': wid,
                'host': (host or '').strip(),
                'session': (session or '').strip(),
                'ws_id': (ws_id or '').strip(),
                'ws_name': (ws_name or '').strip(),
                'is_placeholder': False,
            }
            _STORE.panes[wid] = rec
        else:
            rec['ws_id'] = (ws_id or '').strip()
            rec['ws_name'] = (ws_name or '').strip()
            if host is not None:
                rec['host'] = host.strip()
            if session is not None:
                rec['session'] = session.strip()
        # Keep bound nonce metadata in sync with updated workspace membership
        nonce = _STORE.window_nonces.get(wid)
        if nonce and nonce in _STORE.nonces:
            _STORE.nonces[nonce]['ws_id'] = rec['ws_id']
            if host is not None:
                _STORE.nonces[nonce]['host'] = rec['host']
            if session is not None:
                _STORE.nonces[nonce]['session'] = rec['session']


def get_pane_identity(window_id: int | None) -> dict[str, Any] | None:
    """Return a copy of the registered trusted pane identity, or None."""
    if window_id is None:
        return None
    with _LOCK:
        rec = _STORE.panes.get(int(window_id))
        return dict(rec) if rec is not None else None


def unregister_pane(window_id: int | None) -> None:
    """Remove pane identity and revoke its control nonce on window close."""
    if window_id is None:
        return
    wid = int(window_id)
    with _LOCK:
        _STORE.panes.pop(wid, None)
        nonce = _STORE.window_nonces.pop(wid, None)
        if nonce:
            _STORE.nonces.pop(nonce, None)


def resolve_pane_identity(window: Any) -> dict[str, Any] | None:
    """Resolve trusted pane identity for `window` from registry or immutable cmdline.

    NEVER trusts mutable OSC-writable `window.user_vars` as identity authority.
    """
    if window is None:
        return None
    wid = getattr(window, 'id', None)
    if wid is not None:
        existing = get_pane_identity(wid)
        if existing is not None:
            return existing

    from . import remote_context
    derived = remote_context.extract_cmdline_identity(window)
    if derived is not None:
        if wid is not None:
            return register_pane(
                wid,
                host=derived.get('host') or '',
                session=derived.get('session') or '',
                ws_id=derived.get('ws_id') or '',
                ws_name=derived.get('ws_name') or '',
                is_placeholder=bool(derived.get('is_placeholder')),
            )
        return derived
    return None


def register_tabs_panes(
    tabs: list[Any],
    *,
    host: str,
    ws_id: str,
    ws_name: str,
    is_placeholder: bool = False,
    nonce_by_session: dict[str, str] | None = None,
    placeholder_nonce: str = '',
) -> None:
    """Register all live windows in `tabs` into the trusted pane registry."""
    from . import remote_context
    for t in tabs:
        for w in getattr(t, 'windows', ()) or ():
            if getattr(w, 'destroyed', False):
                continue
            wid = getattr(w, 'id', None)
            if wid is None:
                continue
            derived = remote_context.extract_cmdline_identity(w) or {}
            sess = (derived.get('session') or '').strip()
            if not sess and not is_placeholder:
                # Launch-time --var is safe immediately upon creation inside Kitty
                uv = getattr(w, 'user_vars', None) or {}
                sess = (uv.get('shpool_session') or '').strip()
            nonce = placeholder_nonce if is_placeholder else (nonce_by_session or {}).get(sess, '')
            register_pane(
                wid,
                host=host,
                session=sess,
                ws_id=ws_id,
                ws_name=ws_name,
                is_placeholder=is_placeholder,
                nonce=nonce,
            )


def is_placeholder_window(window: Any) -> bool:
    """Return True iff `window` is a trusted reattach placeholder window."""
    ident = resolve_pane_identity(window)
    return bool(ident and ident.get('is_placeholder'))


def sanitize_reserved_user_var(window: Any, key: str) -> None:
    """Restore or strip a reserved identity user_var after an untrusted OSC SetUserVar."""
    if window is None or key not in RESERVED_IDENTITY_VARS:
        return
    uv = getattr(window, 'user_vars', None)
    if not isinstance(uv, dict):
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
    if expected:
        uv[key] = expected
    else:
        uv.pop(key, None)


# --- Window & tab session names (trusted) ---

def window_session_name(window: Any) -> str:
    """Return Kitty's native session name (or trusted registry fallback) for `window`."""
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
    """Return Kitty's native session name (or trusted registry fallback) for `tab`."""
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
    """Update Kitty's native session name on both `tab` and all of its live windows."""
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
    detached: bool = False,
    detaching: bool = False,
    taken_over_by: str = '',
    session_name: str | None = None,
) -> str:
    sname = (session_name or '').strip() or make_kitty_session_name(host, ws_id)
    with _LOCK:
        # Enforce invariant: at most one Workspace record per (host, ws_id)
        for existing_key, existing_meta in list(_STORE.workspaces.items()):
            if existing_key != (os_wid, sname) and existing_meta.get('host') == host and existing_meta.get('ws_id') == ws_id:
                _STORE.workspaces.pop(existing_key, None)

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
    """Resolve the workspace entry for `window` strictly via session & trusted identity.

    Never uses a heuristic fallback to "the only workspace in the OS window",
    preventing cross-host pane kills or cross-workspace tab opens (P0-3).
    """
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
        # 1. Exact (os_wid, session_name) lookup — verify no conflicting trusted host
        if sname:
            meta = _STORE.workspaces.get((os_wid, sname))
            if meta is not None:
                if ident_host and ident_host != meta.get('host'):
                    return None
                if ident_ws_id and ident_ws_id != meta.get('ws_id'):
                    return None
                return dict(meta)

        # 2. Exact trusted (host, ws_id) match within this OS window
        if ident_host and ident_ws_id:
            for (ow, _sn), meta in _STORE.workspaces.items():
                if ow == os_wid and meta.get('host') == ident_host and meta.get('ws_id') == ident_ws_id:
                    return dict(meta)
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
            # Active tab is explicitly a non-workspace (e.g. local) tab: do NOT
            # fall back to another workspace in the same OS window.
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
    """Atomically claim an in-flight attach slot for `(host, ws_id)`. Returns False if already attaching."""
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


def mark_os_window_detached(
    os_wid: int,
    new_owner_host: str = '',
    session_name: str | None = None,
) -> None:
    with _LOCK:
        key = _resolve_key_locked(os_wid, session_name)
        meta = _STORE.workspaces.get(key) if key is not None else None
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
        if session_name is not None:
            _STORE.workspaces.pop((os_wid, session_name), None)
        else:
            for k in [k for k in _STORE.workspaces if k[0] == os_wid]:
                _STORE.workspaces.pop(k, None)


def rekey_workspace_os_window(old_os_wid: int, new_os_wid: int, session_name: str) -> dict[str, Any] | None:
    """Move a workspace registration from `old_os_wid` to `new_os_wid` preserving identity/generation."""
    with _LOCK:
        meta = _STORE.workspaces.pop((old_os_wid, session_name), None)
        if meta is None:
            return None
        meta['os_wid'] = new_os_wid
        _STORE.workspaces[(new_os_wid, session_name)] = meta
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


# --- Session colors (atomic persistence) ---

def _load_session_colors_locked() -> None:
    try:
        mtime = os.stat(SESSION_COLORS_FILE).st_mtime
    except OSError:
        return
    if mtime == _STORE.session_colors_mtime:
        return
    data = json_store.read_json(SESSION_COLORS_FILE)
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
    if json_store.atomic_write_json(SESSION_COLORS_FILE, _STORE.session_colors, indent=2, sort_keys=True):
        with suppress(OSError):
            _STORE.session_colors_mtime = os.stat(SESSION_COLORS_FILE).st_mtime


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


# --- Session orders (atomic persistence) ---

def _load_session_orders_locked() -> None:
    if _STORE.session_orders_loaded:
        return
    _STORE.session_orders_loaded = True
    data = json_store.read_json(SESSION_ORDERS_FILE)
    if isinstance(data, dict):
        for k, v in data.items():
            if str(k).isdigit() and isinstance(v, list):
                _STORE.session_orders[int(k)] = [str(s) for s in v if s]


def _save_session_orders_locked() -> None:
    payload = {str(k): list(v) for k, v in _STORE.session_orders.items() if v}
    json_store.atomic_write_json(SESSION_ORDERS_FILE, payload, separators=(',', ':'))


def load_session_orders_disk() -> dict[int, list[str]]:
    out: dict[int, list[str]] = {}
    data = json_store.read_json(SESSION_ORDERS_FILE)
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


def reset_for_tests() -> None:
    """Clear mutable registry state for hermetic unit tests."""
    with _LOCK:
        _STORE.workspaces.clear()
        _STORE.panes.clear()
        _STORE.nonces.clear()
        _STORE.window_nonces.clear()
        _STORE.ws_owners_cache.clear()
        _STORE.ws_owners_version = 0
        _STORE.last_active_tab.clear()
        _STORE.session_colors.clear()
        _STORE.session_colors_mtime = -1.0
        _STORE.session_orders.clear()
        _STORE.session_orders_loaded = False
        _STORE.attaching.clear()
