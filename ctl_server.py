"""Host-scoped local Unix socket JSON-RPC server for `kmux-ctl` and helper signals inside Kitty.

Lifecycle & concurrency model (P0-7 / P1-5 / C-7):
  - All process-lifetime state lives in `_CtlStore` (migrated safely across
    `importlib.reload`), storing a single repeating drain timer id so reloads
    and restarts NEVER accumulate extra timers.
  - Pending main-thread requests carry a `cancelled` flag set on timeout so
    timed-out ops never execute late.
  - Each `--wait` call owns a single `_Waiter` record cleaned up in one
    `finally:` block and reports the real `window.child_exit_code`.
  - Window launches use `kitty.launch.launch(..., target_tab=..., rc_from_window=...)`
    directly (returning the real `Window` object on Kitty 0.51 and targeting the
    caller's OS window/tab without stealing focus).
  - Requests are fully validated before any UI or pane-seq side effects.
  - `op == 'signal'` is strictly restricted to the local 0600 socket (`bound_host == 'local'`).
"""

from __future__ import annotations

import base64
from contextlib import suppress
import json
import math
import os
import re
import select
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from typing import Any

from . import config as mux_config
from . import kmux_ctl
from . import mainthread
from . import manifest
from . import mux as shpool_mux
from . import panel_proto
from . import paths
from . import plugins as mux_plugins
from . import registry
from . import remote_context
from . import ssh_util
from . import state as shpool_state
from . import tab_model
from . import telemetry
from . import tunnels as mux_tunnels
from . import ws_sync
from . import zmx

MAX_REQUEST_BYTES = 262144
MAX_SEND_PAYLOAD_BYTES = 196608
MAX_CAPTURE_OUTPUT_BYTES = 4 * 1024 * 1024
MAIN_THREAD_TIMEOUT_SECS = 8.0
DEFAULT_WAIT_CMD_TIMEOUT_SECS = 300.0
MAX_WAIT_TIMEOUT_SECS = 3600.0
MAX_CONCURRENT_CONNS = 32
DEFAULT_SCREENSHOT_TIMEOUT_SECS = 8.0
MAX_SCREENSHOT_TIMEOUT_SECS = 30.0
SCREENSHOT_SEND_TIMEOUT_SECS = 30.0
LARGE_SEND_TIMEOUT_SECS = 30.0
_PID_MONITOR_FALLBACK_GRACE_SECS = 0.5
_MANIFEST_PERSISTED_VARS = frozenset(('remote_cwd', 'tab_name', 'pin_icon', 'notify_suppress', 'notify_always', 'notify_priority'))
_VALID_DIRECTIONS = frozenset(('left', 'right', 'up', 'down', 'vsplit', 'hsplit', ''))
_VALID_EDGES = frozenset(('top', 'bottom', 'left', 'right', ''))
_VALID_TAB_LOCATIONS = frozenset(('', 'last', 'after', 'neighbor', 'before', 'first'))
_TAB_BIAS_MIN = 0.05
_TAB_BIAS_MAX = 0.95
_TAB_BIAS_RESIZE_DEBOUNCE_SECS = 0.22
_TAB_BIAS_CLOSE_DEBOUNCE_SECS = 0.05
_RECENT_PANEL_CALLER_TTL_SECS = 15.0
_IN_TAB_BIAS_SYNC = False


class _Waiter:
    """Single lifecycle record for a `--wait` caller (cleaned up in one place)."""

    __slots__ = (
        'token',
        'event',
        'window_id',
        'exit_code',
        'done',
        'has_pid_monitor',
        'closed_at',
        'fallback_exit_code',
    )

    def __init__(self, token: str) -> None:
        self.token = token
        self.event = threading.Event()
        self.window_id: int | None = None
        self.exit_code: int | None = None
        self.done: bool = False
        self.has_pid_monitor: bool = False
        self.closed_at: float = 0.0
        self.fallback_exit_code: int = 0


class _CtlStore:
    """Process-lifetime ctl_server state preserved and migrated across `importlib.reload`."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.servers: dict[str, '_HostCtlServer'] = {}
        self.waiters: dict[str, _Waiter] = {}
        self.boss_ref: list[Any] = [None]
        self.conn_sem = threading.BoundedSemaphore(MAX_CONCURRENT_CONNS)
        self.tab_bias_state: dict[int, dict[str, Any]] = {}
        self.tab_bias_timers: dict[int, int] = {}
        self.in_tab_overlays: dict[int, dict[str, Any]] = {}
        self.in_tab_tab_state: dict[int, dict[str, Any]] = {}
        self.recent_panel_callers: dict[str, tuple[int, float]] = {}
        self.screenshot_lock = threading.Lock()
        self.screenshot_switch_depth: int = 0


def _migrate_store(prev: Any) -> _CtlStore:
    fresh = _CtlStore()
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


_STORE: _CtlStore = _migrate_store(globals().get('_STORE'))
_LOCK = _STORE.lock

safe_host_slug = paths.safe_host_slug


def local_ctl_sock_path(host: str, kitty_pid: int | None = None) -> str:
    return paths.ctl_sock_path(host, kitty_pid)


def is_screenshot_switching() -> bool:
    """Return True while `screenshot` is performing a transient tab/pane switch-and-restore."""
    return int(getattr(_STORE, 'screenshot_switch_depth', 0) or 0) > 0


def _waitstatus_to_exitcode(exit_status: Any, exc: BaseException | None = None) -> int:
    if exc is not None:
        return -1
    if isinstance(exit_status, int) and not isinstance(exit_status, bool):
        try:
            return int(os.waitstatus_to_exitcode(exit_status))
        except (ValueError, OSError, AttributeError):
            return int(exit_status)
    return 0


def _complete_waiter(waiter: _Waiter, exit_code: int) -> bool:
    with _LOCK:
        if waiter.done:
            return False
        waiter.exit_code = int(exit_code)
        waiter.done = True
    waiter.event.set()
    return True


def _schedule_waiter_fallback(waiter: _Waiter, fallback_code: int) -> None:
    """Schedule a short fallback wake if Kitty's `child_death_callback` never fires (e.g. manual force-close)."""
    if threading.current_thread() is not threading.main_thread():
        return
    add_timer, _remove_timer, _wakeup = mainthread._get_kitty_loop_hooks()
    if add_timer is None:
        return
    with suppress(Exception):
        add_timer(
            lambda _tid, _w=waiter, _c=fallback_code: _complete_waiter(_w, _c),
            _PID_MONITOR_FALLBACK_GRACE_SECS,
            False,
        )


def notify_window_closed(window: Any) -> None:
    """Called from `watcher.on_close` to wake any `--wait` caller (fallback when `child_death_callback` didn't fire)."""
    if window is None:
        return
    wid = getattr(window, 'id', None)
    raw_code = getattr(window, 'child_exit_code', None)
    child_died = bool(getattr(window, 'child_died', False))
    exit_code = int(raw_code) if (isinstance(raw_code, int) and not isinstance(raw_code, bool)) else 0
    uv = getattr(window, 'user_vars', None) or {}
    ident = registry.get_pane_identity(wid) if wid is not None else None
    tok_hint = ((ident.get('wait_token') or '').strip() if ident else '') or str(uv.get('kmux_wait_token') or '').strip()

    complete_now: list[_Waiter] = []
    defer_fallback: list[_Waiter] = []
    now = time.monotonic()
    with _LOCK:
        matched: list[_Waiter] = []
        if tok_hint and tok_hint in _STORE.waiters:
            matched.append(_STORE.waiters[tok_hint])
        if wid is not None:
            for w in _STORE.waiters.values():
                if w.window_id == int(wid) and w not in matched:
                    matched.append(w)
        for w in matched:
            if w.done:
                continue
            # Kitty 0.51 fires Boss.on_child_death(wid, False, 0, False) on PTY hangup
            # BEFORE waitpid(); defer briefly so child_death_callback delivers real status.
            if getattr(w, 'has_pid_monitor', False) and not child_died and exit_code == 0:
                if getattr(w, 'closed_at', 0.0) <= 0.0:
                    w.closed_at = now
                    w.fallback_exit_code = exit_code
                defer_fallback.append(w)
            else:
                complete_now.append(w)
    for w in complete_now:
        _complete_waiter(w, exit_code)
    for w in defer_fallback:
        _schedule_waiter_fallback(w, exit_code)

    if uv.get('kmux_ephemeral_panel') == '1':
        ret_raw = str(uv.get('kmux_return_os_wid') or '').strip()
        if ret_raw.isdigit():
            with suppress(Exception):
                panel_proto.restore_focus_os_window(int(ret_raw))


def _window_host(window: Any) -> str:
    if window is None or getattr(window, 'destroyed', False):
        return ''
    ident = registry.resolve_pane_identity(window)
    if ident:
        ch = (ident.get('ctl_host') or '').strip()
        if ch:
            return ch
        h = (ident.get('host') or '').strip()
        if h:
            return h
    ctx = remote_context.detect_remote_context(window)
    return (ctx.get('host') or '').strip()


def _host_matches(win_host: str, bound_host: str) -> bool:
    """Strict host scoping: exact match only (never equates `user@host` with `host`, C-7)."""
    if bound_host == 'local':
        return (not win_host) or ssh_util.is_local_host(win_host)
    return bool(win_host) and win_host == bound_host


def _find_host_windows(
    boss: Any,
    bound_host: str,
    *,
    include_ephemeral_panels: bool = False,
) -> list[tuple[Any, Any, Any]]:
    out: list[tuple[Any, Any, Any]] = []
    for tm in getattr(boss, 'all_tab_managers', ()) or ():
        for t in getattr(tm, 'tabs', ()) or ():
            for w in getattr(t, 'windows', ()) or ():
                if getattr(w, 'destroyed', False):
                    continue
                if not include_ephemeral_panels and (getattr(w, 'user_vars', None) or {}).get('kmux_ephemeral_panel') == '1':
                    continue
                if _host_matches(_window_host(w), bound_host):
                    out.append((tm, t, w))
    return out


def _parse_window_id_target(target: str) -> int | None:
    """Parse an explicit Kitty window ID target (`'42'` or `'win:42'`)."""
    s = (target or '').strip()
    if not s:
        return None
    if s.startswith('win:'):
        s = s[4:].strip()
    if s.isdigit():
        val = int(s)
        return val if val > 0 else None
    return None


def _resolve_request_host(
    bound_host: str,
    req: dict[str, Any],
    op: str,
) -> tuple[str, bool, str]:
    """Resolve effective target host for `req` and enforce `[ctl]` cross-host policy.

    Returns `(target_host, is_cross_host, error_msg)`.
    """
    norm_op = (op or '').strip().lower().replace('-', '_')
    raw_target = str(req.get('target_host') or req.get('host') or '').strip()
    if norm_op == 'signal':
        if bound_host != 'local':
            return ('', False, 'signal op is only accepted on the local ctl socket')
        if raw_target and not ssh_util.is_local_host(raw_target):
            return ('', False, "op 'signal' is strictly local-only")
        return ('local', False, '')

    if not raw_target:
        return (bound_host, False, '')

    if ssh_util.is_local_host(raw_target):
        resolved = 'local'
    else:
        resolved = mux_config.resolve_host_alias(raw_target)
        if ssh_util.is_local_host(resolved):
            resolved = 'local'
        elif not ssh_util.is_valid_host(resolved):
            return ('', False, f'invalid target host {raw_target!r}')

    if _host_matches(resolved, bound_host):
        return (bound_host, False, '')

    ok, err = mux_config.check_ctl_cross_host_policy(bound_host, resolved, norm_op)
    if not ok:
        return ('', True, err)
    return (resolved, True, '')


def _sanitize_cross_host_req(req: dict[str, Any]) -> dict[str, Any]:
    """Strip caller-host identity fields before dispatching a cross-host RPC."""
    out = dict(req)
    for k in ('caller_token', 'caller_wid', 'caller_session', 'caller_ws_id'):
        out.pop(k, None)
    return out


def _resolve_target_window(
    boss: Any,
    bound_host: str,
    target: str,
    *,
    include_workspace_names: bool = False,
) -> tuple[Any, Any, Any] | None:
    """Single shared target matcher for `focus`, `close`, and `set_var`."""
    if not target:
        return None
    for tm, t, w in _find_host_windows(boss, bound_host, include_ephemeral_panels=True):
        is_ephem = (getattr(w, 'user_vars', None) or {}).get('kmux_ephemeral_panel') == '1'
        ident = registry.resolve_pane_identity(w) or {}
        sess = (ident.get('session') or '').strip()
        keys = [str(w.id), f'win:{w.id}']
        if sess:
            keys.append(sess)
        if include_workspace_names and not is_ephem:
            ws_meta = registry.get_workspace_for_window(w)
            live_ws_name = (ws_meta.get('ws_name') or '').strip() if ws_meta else ''
            keys.extend([
                (ident.get('ws_id') or '').strip(),
                (ident.get('ws_name') or '').strip(),
                live_ws_name,
                str(t.id),
            ])
        if target in keys:
            return (tm, t, w)
    return None


def _record_recent_panel_caller(window: Any) -> None:
    """Remember a closing floating `os-panel`'s originating `kmux_caller_wid` briefly.

    Allows a floating popup that spawns `kmux overlay`/`split`/`new-tab` and exits
    immediately to still resolve back to its originating workspace pane.
    """
    if window is None:
        return
    uv = getattr(window, 'user_vars', None) or {}
    if str(uv.get('kmux_ephemeral_panel') or '').strip() != '1':
        return
    raw_orig = str(uv.get('kmux_caller_wid') or '').strip()
    if not raw_orig.isdigit():
        return
    orig_wid = int(raw_orig)
    wid = getattr(window, 'id', None)
    ident = registry.get_pane_identity(wid) if wid is not None else None
    keys: list[str] = []
    if ident:
        ptok = str(ident.get('pane_token') or '').strip()
        if ptok:
            keys.append(f'tok:{ptok}')
        psess = str(ident.get('session') or '').strip()
        if psess:
            keys.append(f'sess:{psess}')
    uv_sess = str(uv.get('shpool_session') or '').strip()
    if uv_sess:
        sk = f'sess:{uv_sess}'
        if sk not in keys:
            keys.append(sk)
    if not keys:
        return
    now = time.monotonic()
    with _LOCK:
        stale = [
            k for k, (_ow, ts) in _STORE.recent_panel_callers.items()
            if (now - ts) > _RECENT_PANEL_CALLER_TTL_SECS
        ]
        for k in stale:
            _STORE.recent_panel_callers.pop(k, None)
        for k in keys:
            _STORE.recent_panel_callers[k] = (orig_wid, now)


def _lookup_recent_panel_caller_wid(key: str) -> int | None:
    if not key:
        return None
    now = time.monotonic()
    with _LOCK:
        rec = _STORE.recent_panel_callers.get(key)
        if rec is None:
            return None
        orig_wid, ts = rec
        if (now - ts) > _RECENT_PANEL_CALLER_TTL_SECS:
            _STORE.recent_panel_callers.pop(key, None)
            return None
        return int(orig_wid)


def _find_caller_context(
    boss: Any,
    bound_host: str,
    *,
    caller_token: str = '',
    caller_wid: int | None = None,
    caller_session: str = '',
    caller_ws_id: str = '',
    allow_fallback: bool = True,
    allow_ws_id_fallback: bool = True,
    strict_match: bool = False,
    include_ephemeral_panels: bool = False,
    allow_overlay_caller_wid: bool = False,
) -> tuple[Any, Any, Any] | None:
    """Locate the ``(tm, tab, window)`` on ``bound_host`` that originated a ``kmux-ctl`` call.

    Resolution priority (D-3 / E-6d):
      1. ``caller_token`` (unique per-ephemeral-pane token registered at launch).
      2. ``caller_session`` (unique live zmx session on host; checked BEFORE ``caller_wid``
         because reattached zmx shells retain a stale ``KITTY_WINDOW_ID``).
      3. ``caller_wid`` (used when neither token nor session matched).
      4. ``caller_ws_id`` (only when ``allow_ws_id_fallback=True`` — never for ``close``).
      5. Focused/first host window (only when ``allow_fallback=True`` — never for ``close``).

    When ``strict_match=True`` (used by destructive ``close``), an unmatched supplied
    token/session/wid returns ``None`` immediately rather than falling through.
    For non-destructive launches (``strict_match=False``), stale inherited tokens or
    unknown sessions fall through cleanly to the next signal (E-6d).
    """
    candidates = _find_host_windows(
        boss, bound_host, include_ephemeral_panels=include_ephemeral_panels
    )
    if not candidates:
        return None
    if caller_token:
        for tm, t, w in candidates:
            ident = registry.resolve_pane_identity(w) or {}
            if (ident.get('pane_token') or '').strip() == caller_token:
                return (tm, t, w)
        if not include_ephemeral_panels:
            # An os-panel overlay stores its originating window id in `kmux_caller_wid`
            # so nested split/new_tab/overlay launches target the exact originating tab even
            # if the remote CLI did not forward `KMUX_CALLER_WID`.
            panel_rec = registry.find_pane_by_token(caller_token)
            panel_wid = panel_rec.get('window_id') if panel_rec else None
            panel_win = (getattr(boss, 'window_id_map', None) or {}).get(panel_wid) if panel_wid is not None else None
            orig_wid: int | None = None
            if panel_win is not None:
                raw_orig = (getattr(panel_win, 'user_vars', None) or {}).get('kmux_caller_wid', '')
                if isinstance(raw_orig, str) and raw_orig.strip().isdigit():
                    orig_wid = int(raw_orig.strip())
            if orig_wid is None:
                orig_wid = _lookup_recent_panel_caller_wid(f'tok:{caller_token}')
            if orig_wid is not None:
                for tm, t, w in candidates:
                    if getattr(w, 'id', None) == orig_wid:
                        return (tm, t, w)
        if strict_match and not (allow_overlay_caller_wid and caller_wid is not None):
            return None
    if caller_session:
        for tm, t, w in candidates:
            ident = registry.resolve_pane_identity(w) or {}
            if (ident.get('session') or '').strip() == caller_session:
                return (tm, t, w)
        if not include_ephemeral_panels:
            panel_rec = registry.find_pane_by_session(caller_session)
            panel_wid = panel_rec.get('window_id') if panel_rec else None
            panel_win = (getattr(boss, 'window_id_map', None) or {}).get(panel_wid) if panel_wid is not None else None
            orig_wid_s: int | None = None
            if panel_win is not None and registry.is_overlay_panel_window(panel_win):
                raw_orig = (getattr(panel_win, 'user_vars', None) or {}).get('kmux_caller_wid', '')
                if isinstance(raw_orig, str) and raw_orig.strip().isdigit():
                    orig_wid_s = int(raw_orig.strip())
            if orig_wid_s is None:
                orig_wid_s = _lookup_recent_panel_caller_wid(f'sess:{caller_session}')
            if orig_wid_s is not None:
                for tm, t, w in candidates:
                    if getattr(w, 'id', None) == orig_wid_s:
                        return (tm, t, w)
        if strict_match and not (allow_overlay_caller_wid and caller_wid is not None):
            return None
    if caller_wid is not None:
        for tm, t, w in candidates:
            if getattr(w, 'id', None) == caller_wid:
                return (tm, t, w)
        if strict_match:
            return None
    if allow_ws_id_fallback and caller_ws_id:
        for tm, t, w in candidates:
            ident = registry.resolve_pane_identity(w) or {}
            if (ident.get('ws_id') or '').strip() == caller_ws_id:
                return (tm, t, w)
    if not allow_fallback:
        return None
    active_win = getattr(boss, 'active_window', None)
    for tm, t, w in candidates:
        if w is active_win:
            return (tm, t, w)
    return candidates[0]


def reap_closed_waiters(boss: Any) -> int:
    """Fallback waiter cleanup for destroyed windows (called from watcher periodic tick)."""
    if boss is None:
        return 0
    wmap = getattr(boss, 'window_id_map', None) or {}
    finished: list[tuple[_Waiter, int]] = []
    now = time.monotonic()
    with _LOCK:
        for waiter in list(_STORE.waiters.values()):
            if waiter.done or waiter.window_id is None:
                continue
            w = wmap.get(waiter.window_id)
            if w is None or getattr(w, 'destroyed', False):
                raw_code = getattr(w, 'child_exit_code', None) if w is not None else None
                code = int(raw_code) if (isinstance(raw_code, int) and not isinstance(raw_code, bool)) else 0
                child_died = bool(getattr(w, 'child_died', False)) if w is not None else False
                if getattr(waiter, 'has_pid_monitor', False) and not child_died and code == 0:
                    closed_at = getattr(waiter, 'closed_at', 0.0)
                    if closed_at <= 0.0:
                        waiter.closed_at = now
                        waiter.fallback_exit_code = code
                        continue
                    if (now - closed_at) < _PID_MONITOR_FALLBACK_GRACE_SECS:
                        continue
                    code = int(getattr(waiter, 'fallback_exit_code', 0))
                finished.append((waiter, code))
    completed = 0
    for waiter, code in finished:
        if _complete_waiter(waiter, code):
            completed += 1
    with suppress(Exception):
        reap_stale_in_tab_overlays(boss)
    return completed


def _run_on_main_thread(boss: Any, fn: Any, timeout: float = MAIN_THREAD_TIMEOUT_SECS) -> tuple[bool, Any]:
    """Execute ``fn(boss)`` synchronously on Kitty's main thread via the unified ``mainthread`` dispatcher (D-9)."""
    ok, res, err = mainthread.call_sync(lambda: fn(boss), timeout=timeout)
    if not ok:
        return (False, str(err) if err is not None else 'Kitty main thread timed out')
    return (True, res)


def _build_remote_exec_cmd(
    host: str,
    cwd: str,
    cmd_args: list[str],
    env_map: dict[str, str],
    *,
    pane_token: str = '',
) -> list[str]:
    """Build SSH/local command to run an ephemeral command (overlay or ephemeral split)."""
    parts: list[str] = [
        'export KMUX_MANAGED=1',
        'unset ZMX_SESSION KMUX_SESSION SHPOOL_SESSION KMUX_CALLER_WID',
    ]
    if pane_token:
        parts.append(f'export KMUX_PANE_TOKEN={shlex.quote(pane_token)}')
    if cwd:
        parts.append(f'cd {shlex.quote(cwd)} 2>/dev/null || true')
    for k, v in (env_map or {}).items():
        if re.match(r'^[A-Za-z_][A-Za-z0-9_]*$', str(k)):
            parts.append(f'export {k}={shlex.quote(str(v))}')
    if cmd_args:
        cmd_str = ' '.join(shlex.quote(str(a)) for a in cmd_args)
        parts.append(f'exec {cmd_str}')
    else:
        parts.append('exec "${SHELL:-/bin/sh}" -l')
    script = '; '.join(parts)
    if ssh_util.is_local_host(host):
        return ['bash', '-lc', script]
    return ssh_util.ssh_argv(
        host,
        f'bash -lc {shlex.quote(script)}',
        force_tty=True,
        connect_timeout=10,
    )


def _build_managed_exec_cmd(cmd_args: list[str], env_map: dict[str, str]) -> str:
    """Build a shell-quoted POSIX exec string for a managed zmx pane launched with a command."""
    if not cmd_args and not env_map:
        return ''
    parts: list[str] = []
    for k, v in (env_map or {}).items():
        ks = str(k)
        if re.match(r'^[A-Za-z_][A-Za-z0-9_]*$', ks):
            parts.append(f'export {ks}={shlex.quote(str(v))}')
    if cmd_args:
        cmd_str = ' '.join(shlex.quote(str(a)) for a in cmd_args)
        parts.append(f'exec {cmd_str}')
    else:
        parts.append('exec "${SHELL:-/bin/sh}" -l')
    return '; '.join(parts)


_OVERLAY_MIN_COLS = 16
_OVERLAY_MAX_COLS = 240
_OVERLAY_MIN_LINES = 1
_OVERLAY_MAX_LINES = 92


def _parse_overlay_dim_spec(raw: Any, field: str) -> tuple[int | str | None, str]:
    """Validate an overlay dimension (`N` cells or `P%` of originating OS window)."""
    if raw is None or raw == '':
        return (None, '')
    if isinstance(raw, bool):
        return (None, f'{field} must be a positive integer or percentage (e.g. 60 or 80%)')
    if isinstance(raw, int):
        if raw <= 0:
            return (None, f'{field} must be > 0, got {raw!r}')
        return (raw, '')
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return (None, '')
        if s.endswith('%'):
            num_s = s[:-1].strip()
            if not num_s:
                return (None, f'invalid {field} {raw!r}')
            try:
                pct = float(num_s)
            except ValueError:
                return (None, f'invalid {field} {raw!r}')
            if not math.isfinite(pct) or not (0.0 < pct <= 100.0):
                return (None, f'{field} percentage must be in (0, 100], got {raw!r}')
            return (f'{pct:g}%', '')
        if s.startswith('+'):
            s = s[1:]
        if not s.isdigit():
            return (None, f'invalid {field} {raw!r}; expected positive integer or percentage')
        val = int(s)
        if val <= 0:
            return (None, f'{field} must be > 0, got {raw!r}')
        return (val, '')
    return (None, f'invalid {field} {raw!r}')


def _extract_overlay_dim_spec(
    req: dict[str, Any],
    primary: str,
    alias: str,
) -> tuple[int | str | None, str]:
    """Extract and validate an overlay dimension from `primary` or `alias`."""
    val_p, err_p = _parse_overlay_dim_spec(req.get(primary), primary)
    if err_p:
        return (None, err_p)
    val_a, err_a = _parse_overlay_dim_spec(req.get(alias), alias)
    if err_a:
        return (None, err_a)
    if val_p is not None and val_a is not None and val_p != val_a:
        return (None, f'conflicting {primary} ({req.get(primary)!r}) and {alias} ({req.get(alias)!r})')
    return (val_p if val_p is not None else val_a, '')


def _validate_launch_request(op: str, req: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """Validate ALL launch request fields before any UI or pane-seq side effect (P0-7 / D-4)."""
    raw_cmd = req.get('cmd')
    if raw_cmd is None:
        cmd_args: list[str] = []
    elif isinstance(raw_cmd, list) and all(isinstance(x, str) for x in raw_cmd):
        cmd_args = list(raw_cmd)
    else:
        return (None, 'cmd must be a list of strings')

    raw_env = req.get('env')
    if raw_env is None:
        env_map: dict[str, str] = {}
    elif isinstance(raw_env, dict):
        env_map = {str(k): str(v) for k, v in raw_env.items()}
    else:
        return (None, 'env must be an object')

    direction = str(req.get('dir') or req.get('direction') or '').strip().lower()
    if direction not in _VALID_DIRECTIONS:
        return (None, f'invalid dir {direction!r}')

    edge = str(req.get('edge') or '').strip().lower()
    if edge not in _VALID_EDGES:
        return (None, f'invalid edge {edge!r}')

    raw_bias = req.get('bias')
    bias_val: float | None = None
    if raw_bias is not None and raw_bias != '':
        if isinstance(raw_bias, bool):
            return (None, 'bias must be a number in (0, 100)')
        try:
            bf = float(raw_bias)
        except (ValueError, TypeError):
            return (None, f'invalid bias {raw_bias!r}')
        if not math.isfinite(bf) or not (0.0 < bf < 100.0):
            return (None, f'bias must be in (0, 100), got {raw_bias!r}')
        bias_val = bf

    raw_cwd = req.get('cwd')
    cwd = ''
    if raw_cwd is not None and raw_cwd != '':
        cwd = manifest.sanitize_cwd(raw_cwd)
        if not cwd:
            return (None, f'invalid cwd {raw_cwd!r}')

    title = manifest.sanitize_display_str(req.get('title'), max_len=256, default='')
    target = manifest.sanitize_display_str(req.get('target'), max_len=128, default='')
    raw_location = req.get('location')
    location = ''
    if op == 'new_tab':
        if raw_location is not None and not isinstance(raw_location, str):
            return (None, f'invalid location {raw_location!r} (expected after, before, first, or last)')
        location = (raw_location or '').strip().lower()
        if location not in _VALID_TAB_LOCATIONS:
            return (None, f'invalid location {location!r} (expected after, before, first, or last)')
        if location == 'neighbor':
            location = 'after'
        elif not location:
            location = 'last'
    tab_bias = bool(req.get('tab_bias'))
    zoom = bool(req.get('zoom'))
    dont_take_focus = bool(req.get('dont_take_focus'))
    in_pane = bool(req.get('in_pane'))
    in_tab = bool(req.get('in_tab'))
    if op == 'overlay' and in_pane and in_tab:
        return (None, 'in_pane and in_tab are mutually exclusive')
    wait_mode = bool(req.get('wait'))
    ov_cols: int | str | None = None
    ov_lines: int | str | None = None
    if op == 'overlay':
        ov_cols, err_c = _extract_overlay_dim_spec(req, 'columns', 'width')
        if err_c:
            return (None, err_c)
        ov_lines, err_l = _extract_overlay_dim_spec(req, 'lines', 'height')
        if err_l:
            return (None, err_l)
    # Non-wait launches stay zmx-backed (including overlays) so sibling discovery,
    # pane reuse, and restart persistence work automatically once popped to a pane/tab.
    ephemeral = bool(req.get('ephemeral')) or (wait_mode and bool(cmd_args))
    if not ephemeral and (cmd_args or env_map):
        cand_exec = _build_managed_exec_cmd(cmd_args, env_map)
        if len(cand_exec) > manifest.MAX_EXEC_CMD_LEN or manifest.has_control_chars(cand_exec):
            ephemeral = True
    return ({
        'cmd_args': cmd_args,
        'env_map': env_map,
        'direction': direction,
        'edge': edge,
        'bias': bias_val,
        'tab_bias': tab_bias,
        'zoom': zoom,
        'target': target,
        'location': location,
        'cwd': cwd,
        'title': title,
        'dont_take_focus': dont_take_focus,
        'in_pane': in_pane,
        'in_tab': in_tab,
        'ephemeral': ephemeral,
        'columns': ov_cols,
        'lines': ov_lines,
    }, '')


def _parse_caller_wid(req: dict[str, Any]) -> int | None:
    raw = req.get('caller_wid')
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return None


# --- Per-op main-thread handlers ---

def _op_ping(boss: Any, bound_host: str, *, caller_host: str = '') -> dict[str, Any]:
    wins = _find_host_windows(boss, bound_host)
    sessions: list[str] = []
    for _tm, _t, w in wins:
        sn = shpool_state.window_session_name(w)
        if sn and sn not in sessions:
            sessions.append(sn)
    alias = 'local' if bound_host == 'local' else (mux_config.display_host_alias(bound_host) or bound_host)
    res: dict[str, Any] = {
        'ok': True,
        'host': bound_host,
        'host_alias': alias,
        'kitty_pid': os.getpid(),
        'windows': len(wins),
        'sessions': sessions,
    }
    if caller_host and caller_host != bound_host:
        res['caller_host'] = caller_host
    return res


def _op_signal(boss: Any, bound_host: str, req: dict[str, Any]) -> dict[str, Any]:
    if bound_host != 'local':
        return {'ok': False, 'error': 'signal op is only accepted on the local ctl socket'}
    from . import plugins as mux_plugins
    from . import zmx

    raw_wid = req.get('window_id')
    if isinstance(raw_wid, bool) or not isinstance(raw_wid, int):
        return {'ok': False, 'error': 'missing or invalid window_id'}
    kind = str(req.get('kind') or '').strip().lower()
    payload = str(req.get('payload') or '').strip()
    w = (getattr(boss, 'window_id_map', None) or {}).get(raw_wid) if raw_wid > 0 else None
    if w is not None and getattr(w, 'destroyed', False):
        w = None

    if kind == 'before_reconnect':
        meta_obj: dict[str, Any] = {}
        if payload.startswith('{'):
            with suppress(ValueError, TypeError):
                parsed = json.loads(payload)
                if isinstance(parsed, dict):
                    meta_obj = parsed
        target_host = ''
        if w is not None:
            ident_w = registry.resolve_pane_identity(w) or {}
            ctx_w = remote_context.detect_remote_context(w)
            ws_meta_w = registry.get_workspace_for_window(w)
            target_host = (
                (ws_meta_w.get('host') if ws_meta_w else '')
                or ident_w.get('host')
                or ctx_w.get('host')
                or ''
            ).strip()
        if not target_host:
            target_host = str(meta_obj.get('host') or ('' if payload.startswith('{') else payload)).strip()
        if not target_host or ssh_util.is_local_host(target_host) or not ssh_util.is_valid_host(target_host):
            return {'ok': False, 'error': 'missing or invalid remote host'}
        handled = mux_plugins.trigger_reconnect_host(
            boss,
            target_host,
            w,
            reset=bool(meta_obj.get('reset')),
            auth_failed=bool(meta_obj.get('auth_failed')),
            auto=bool(meta_obj.get('auto')),
            reason=str(meta_obj.get('reason') or ''),
            only_if_handled=True,
        )
        return {'ok': True, 'host': target_host, 'handled': bool(handled)}

    if kind == 'latency_degraded':
        meta_obj = {}
        if payload.startswith('{'):
            with suppress(ValueError, TypeError):
                parsed = json.loads(payload)
                if isinstance(parsed, dict):
                    meta_obj = parsed
        target_host = str(meta_obj.get('host') or ('' if payload.startswith('{') else payload)).strip()
        if not target_host or ssh_util.is_local_host(target_host) or not ssh_util.is_valid_host(target_host):
            return {'ok': False, 'error': 'missing or invalid remote host'}
        lat_snap = {
            'last_rtt_ms': meta_obj.get('last_rtt_ms'),
            'p50_ms': meta_obj.get('p50_ms'),
            'p90_ms': meta_obj.get('p90_ms'),
            'max_ms': meta_obj.get('max_ms'),
            'baseline_ms': meta_obj.get('baseline_ms'),
            'sample_count': int(meta_obj.get('sample_count') or 0),
            'missed_pings': int(meta_obj.get('missed_pings') or 0),
            'ping_timeout_ms': int(meta_obj.get('ping_timeout_ms') or 0),
            'health': str(meta_obj.get('health') or 'degraded'),
            'state': 'connected',
            'updated_at': time.monotonic(),
        }
        telemetry.update_host_tunnel_latency(target_host, lat_snap)
        mux_plugins.mark_tab_bars_dirty(boss)
        disp_host = mux_config.display_host_alias(target_host)
        missed = int(lat_snap.get('missed_pings') or 0)
        p50 = lat_snap.get('p50_ms')
        p90 = lat_snap.get('p90_ms')
        if missed > 0:
            to_secs = max(1, int(round((int(lat_snap.get('ping_timeout_ms') or 5000)) / 1000.0)))
            body = f'Tunnel ping timed out (>{to_secs}s) — reset SSH ControlMaster if unresponsive'
        elif (
            isinstance(p50, int)
            and isinstance(p90, int)
            and p90 >= int(p50 * 1.8)
            and (p90 - p50) >= 60
        ):
            body = f'p50 {p50}ms · p90 {p90}ms — reset SSH ControlMaster if sluggish'
        elif isinstance(p90, int):
            p50_part = f' (p50 {p50}ms)' if isinstance(p50, int) else ''
            body = f'p90 {p90}ms{p50_part} — reset SSH ControlMaster if sluggish'
        else:
            body = 'SSH tunnel latency degraded — reset SSH ControlMaster if sluggish'
        mux_plugins.notify(boss, f'SSH latency degraded ({disp_host})', body)
        return {'ok': True, 'host': target_host}

    if w is None:
        return {'ok': False, 'error': f'window {raw_wid} not found'}
    ident = registry.resolve_pane_identity(w) or {}

    if kind == 'reconnect_host':
        ctx = remote_context.detect_remote_context(w)
        ws_meta = registry.get_workspace_for_window(w)
        target_host = (
            (ws_meta.get('host') if ws_meta else '')
            or ident.get('host')
            or ctx.get('host')
            or ''
        ).strip()
        if not target_host or ssh_util.is_local_host(target_host) or not ssh_util.is_valid_host(target_host):
            return {'ok': False, 'error': 'window has no valid remote host'}
        mux_plugins.trigger_reconnect_host(boss, target_host, w)
        return {'ok': True, 'host': target_host}

    if kind == 'taken_over':
        os_wid = registry.os_window_id_for_window(w)
        meta = registry.get_workspace_for_window(w)
        if os_wid is None or not meta:
            return {'ok': False, 'error': 'window does not belong to an attached workspace'}
        if not meta.get('detached'):
            clean_owner = manifest.sanitize_display_str(payload, max_len=128, default='another client')
            shpool_mux.transition_os_window_to_taken_over(
                boss,
                os_wid,
                meta['host'],
                meta['ws_id'],
                meta.get('ws_name') or meta['ws_id'],
                clean_owner,
                shpool_state,
            )
            mux_plugins.mark_tab_bars_dirty(boss)
        return {'ok': True}

    if kind == 'host_rebooted':
        target_host = (ident.get('host') or '').strip()
        if not target_host or ssh_util.is_local_host(target_host):
            return {'ok': False, 'error': 'window has no valid remote host'}
        count = shpool_mux.transition_host_workspaces_to_rebooted(boss, target_host, shpool_state)
        if count > 0:
            mux_plugins.mark_tab_bars_dirty(boss)
            disp_host = mux_config.display_host_alias(target_host)
            mux_plugins.notify(
                boss,
                f'Host rebooted ({disp_host})',
                f'Paused {count} workspace(s) to protect saved state — press Enter (or a for all) when ready to resurrect',
            )
        return {'ok': True, 'host': target_host, 'transitioned': count}

    if kind == 'reattach':
        if not registry.is_placeholder_window(w):
            return {'ok': False, 'error': 'window is not a reattach placeholder'}
        os_wid = registry.os_window_id_for_window(w)
        host = (ident.get('host') or '').strip()
        ws_id = (ident.get('ws_id') or '').strip()
        if not (os_wid and host and ws_id):
            return {'ok': False, 'error': 'placeholder missing workspace identity'}
        ok, err = shpool_mux.reattach_workspace_in_place(boss, os_wid, host, ws_id, shpool_state)
        return {'ok': ok, 'error': err} if not ok else {'ok': True}

    if kind == 'reattach_all_host':
        if not registry.is_placeholder_window(w):
            return {'ok': False, 'error': 'window is not a reattach placeholder'}
        host = (ident.get('host') or '').strip()
        if not host:
            return {'ok': False, 'error': 'placeholder missing host identity'}
        started, err = shpool_mux.reattach_all_rebooted_for_host(boss, host, shpool_state)
        return {'ok': True, 'started': started} if started > 0 else {'ok': False, 'error': err}

    if kind == 'pane_session':
        if not payload or not zmx.is_valid_session_name(payload):
            return {'ok': False, 'error': 'invalid session name'}
        if not ident.get('host'):
            return {'ok': False, 'error': 'window is not a managed pane'}
        registry.update_pane_session(raw_wid, payload)
        uv_w = getattr(w, 'user_vars', None)
        if isinstance(uv_w, dict):
            uv_w['shpool_session'] = payload
        mux_plugins.mark_tab_bars_dirty(boss)
        return {'ok': True, 'session': payload}

    if kind in ('pane_attach', 'pane_reattached'):
        telemetry.record_window_attach(raw_wid)
        return {'ok': True, 'window_id': raw_wid}

    return {'ok': False, 'error': f'unknown signal kind {kind!r}'}


def _op_focus(boss: Any, bound_host: str, req: dict[str, Any]) -> dict[str, Any]:
    target = str(req.get('target') or '').strip()
    if not target:
        return {'ok': False, 'error': 'missing target'}
    found = _resolve_target_window(boss, bound_host, target, include_workspace_names=True)
    if found is None:
        return {'ok': False, 'error': f'target {target!r} not found on host {bound_host}'}
    tm, t, w = found
    from kitty.fast_data_types import focus_os_window
    ow_id = getattr(tm, 'os_window_id', None)
    unzoomed = telemetry.unzoom_tab_if_switching_pane(t, w)
    with suppress(Exception):
        tm.set_active_tab(t)
    with suppress(Exception):
        t.set_active_window(w)
    if unzoomed and ow_id is not None:
        sname = shpool_state.tab_session_name(t) or None
        if sname:
            with suppress(Exception):
                ws_sync.schedule_save(boss, ow_id, session_name=sname)
    if ow_id is not None:
        with suppress(Exception):
            focus_os_window(ow_id)
    with suppress(Exception):
        shpool_state.sync_tab_bar_filter(boss)
    with suppress(Exception):
        tm.mark_tab_bar_dirty()
    ident = registry.resolve_pane_identity(w) or {}
    return {'ok': True, 'window_id': w.id, 'tab_id': t.id, 'session': ident.get('session') or ''}


def _extract_close_kill_plan(boss: Any, bound_host: str, matched: Any) -> dict[str, Any] | None:
    """Return zmx kill metadata for a managed pane, or None for unmanaged/ephemeral/detached panes."""
    if matched is None or getattr(matched, 'destroyed', False):
        return None
    ws_meta = shpool_state.get_workspace_for_window(matched)
    if registry.is_placeholder_window(matched) or (ws_meta and ws_meta.get('detached')):
        return None
    ident = registry.resolve_pane_identity(matched) or {}
    ctx = remote_context.detect_remote_context(matched)
    p_sess = str(ident.get('session') or ctx.get('session') or '').strip()
    if not p_sess or not zmx.is_valid_session_name(p_sess):
        return None
    p_host = str(
        (ws_meta.get('host') if ws_meta else '')
        or ident.get('host')
        or ctx.get('host')
        or bound_host
        or ''
    ).strip()
    if not p_host:
        return None
    if ws_meta:
        os_wid = registry.os_window_id_for_window(matched)
        sname = ws_meta.get('session_name') or shpool_state.make_kitty_session_name(
            ws_meta['host'], ws_meta['ws_id']
        )
        return {
            'kind': 'workspace',
            'host': p_host,
            'session': p_sess,
            'ws_id': str(ws_meta.get('ws_id') or ''),
            'client_id': str(ws_meta.get('client_id') or ''),
            'os_wid': os_wid,
            'session_name': sname,
        }
    return {
        'kind': 'standalone',
        'host': p_host,
        'session': p_sess,
    }


def _kill_standalone_zmx_session(host: str, session: str) -> tuple[bool, str]:
    """Kill a standalone (non-workspace) managed zmx session and clean up its pane-vars file."""
    if not session or not zmx.is_valid_session_name(session):
        return (False, 'invalid session name')
    if ssh_util.is_local_host(host):
        zmx_bin = zmx.find_local_zmx()
        if not zmx_bin:
            return (False, 'zmx not found')
        try:
            res = subprocess.run(
                [zmx_bin, 'kill', '--force', session],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=4.0,
                env=zmx.local_zmx_env(),
                check=False,
            )
        except Exception as exc:
            return (False, str(exc))
        pv_path = os.path.join(paths.pane_vars_dir(), f'{session}.json')
        with suppress(OSError):
            os.unlink(pv_path)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or '').strip()
            return (False, err or f'zmx kill exited {res.returncode}')
        return (True, '')

    if not ssh_util.is_valid_host(host):
        return (False, f'invalid host {host!r}')
    remote_cmd = (
        f"{zmx.REMOTE_ZMX_FIND_SH}; "
        f'if [ -n "$ZMX" ]; then "$ZMX" kill --force {shlex.quote(session)}; fi; '
        f'rm -f "$HOME/.local/state/kitty-mux/pane-vars/{session}.json" 2>/dev/null || true'
    )
    try:
        res = ssh_util.run_remote_cmd(
            host,
            remote_cmd,
            mux_only=False,
            batch_mode=True,
            connect_timeout=4,
            timeout=5.0,
        )
    except Exception as exc:
        return (False, str(exc))
    if res.returncode != 0:
        err = (res.stderr or res.stdout or '').strip()
        return (False, err or f'remote zmx kill exited {res.returncode}')
    return (True, '')


def _flush_workspace_save_from_bg(boss: Any, os_wid: int, session_name: str) -> bool:
    """Serialize on Kitty's main thread and save on the current background thread (no main-thread I/O)."""
    if boss is None:
        return False

    def _serialize_step(b: Any) -> dict[str, Any] | None:
        meta = registry.get_os_window_workspace(os_wid, session_name=session_name)
        if not meta or meta.get('detached'):
            return None
        tm = (getattr(b, 'os_window_map', None) or {}).get(os_wid)
        if tm is None:
            return None
        payload = shpool_mux.serialize_tab_manager_to_workspace(tm, meta)
        if payload is None:
            return None
        host = str(meta.get('host') or '')
        ws_id = str(meta.get('ws_id') or '')
        client_id = str(meta.get('client_id') or '')
        sig = ws_sync.compute_payload_sig(payload)
        with ws_sync._LOCK:
            slot = ws_sync._slot_for_locked(host, ws_id)
            dispatch_dirty_at = slot.last_dirty_at
        return {
            'host': host,
            'ws_id': ws_id,
            'client_id': client_id,
            'sig': sig,
            'payload': payload,
            'dispatch_dirty_at': dispatch_dirty_at,
        }

    for attempt in range(2):
        ok_ser, job = _run_on_main_thread(boss, _serialize_step, timeout=MAIN_THREAD_TIMEOUT_SECS)
        if not ok_ser or not isinstance(job, dict):
            return False
        ok_s, data_s, err_s = shpool_mux.save_workspace(
            job['host'], job['payload'], job['client_id'], timeout=4.0, batch_mode=True
        )
        ok_app, applied = _run_on_main_thread(
            boss,
            lambda b, _j=job, _ok=ok_s, _d=data_s, _e=err_s: ws_sync._apply_save_result_on_main(
                b,
                _j['host'],
                _j['ws_id'],
                _j['sig'],
                _ok,
                _d,
                _e,
                clear_inflight=False,
                dispatch_dirty_at=_j['dispatch_dirty_at'],
            ),
            timeout=MAIN_THREAD_TIMEOUT_SECS,
        )
        if ok_app and applied:
            return True
        if err_s != 'stale_rev' or attempt > 0:
            return False
    return False


def _execute_close_kill_plan(boss: Any, plan: dict[str, Any]) -> tuple[bool, str]:
    """Execute a prepared zmx kill plan on a background thread before closing the Kitty window."""
    kind = plan.get('kind')
    host = str(plan.get('host') or '').strip()
    session = str(plan.get('session') or '').strip()
    if not host or not session:
        return (False, 'missing host or session')
    if kind == 'workspace':
        ws_id = str(plan.get('ws_id') or '').strip()
        client_id = str(plan.get('client_id') or '').strip()
        ok_k, _data_k, err_k = shpool_mux.kill_workspace_panes(host, ws_id, [session], client_id)
        if not ok_k and err_k == 'requested sessions do not belong to workspace':
            # Newly split pane not yet flushed by 1.5s ws_sync debounce: flush save and retry once.
            flushed = False
            if boss is not None and plan.get('os_wid') is not None:
                flushed = _flush_workspace_save_from_bg(
                    boss, int(plan['os_wid']), str(plan.get('session_name') or '')
                )
            elif isinstance(plan.get('_snapshot_payload'), dict):
                ok_s, _data_s, _err_s = shpool_mux.save_workspace(
                    host, plan['_snapshot_payload'], client_id, timeout=4.0, batch_mode=True
                )
                flushed = bool(ok_s)
            if flushed:
                ok_k, _data_k, err_k = shpool_mux.kill_workspace_panes(host, ws_id, [session], client_id)
        return (ok_k, err_k)
    return _kill_standalone_zmx_session(host, session)


def _op_close_prepare(
    boss: Any,
    bound_host: str,
    req: dict[str, Any],
    *,
    defer_managed_close: bool = True,
) -> dict[str, Any]:
    caller_token = str(req.get('caller_token') or '').strip()
    caller_wid = _parse_caller_wid(req)
    caller_sess = str(req.get('caller_session') or req.get('session') or '').strip()
    target = str(req.get('target') or '').strip()

    matched = None
    if target:
        found = _resolve_target_window(boss, bound_host, target, include_workspace_names=False)
        matched = found[2] if found else None
    else:
        # P1-5 / D-3 / E-6d: Destructive close requires an exact pane match (never fall through on mismatch).
        # Allow self-close from ephemeral os-panel overlays via caller_token / caller_wid.
        ctx = _find_caller_context(
            boss,
            bound_host,
            caller_token=caller_token,
            caller_wid=caller_wid,
            caller_session=caller_sess,
            allow_fallback=False,
            allow_ws_id_fallback=False,
            strict_match=True,
            include_ephemeral_panels=True,
        )
        matched = ctx[2] if ctx else None
        if matched is None:
            return {'ok': False, 'error': 'refusing close without explicit target or resolved caller window'}
    if matched is None:
        return {'ok': False, 'error': f'pane {target!r} not found on host {bound_host}'}
    wid = matched.id
    plan = _extract_close_kill_plan(boss, bound_host, matched)
    if plan is not None and defer_managed_close:
        return {'ok': True, 'closed_window_id': wid, '_close_kill_plan': plan}
    if plan is not None and plan.get('kind') == 'workspace' and plan.get('os_wid') is not None:
        with suppress(Exception):
            os_wid = int(plan['os_wid'])
            meta = registry.get_os_window_workspace(os_wid, session_name=str(plan.get('session_name') or ''))
            tm = (getattr(boss, 'os_window_map', None) or {}).get(os_wid)
            if meta and tm is not None:
                snap = shpool_mux.serialize_tab_manager_to_workspace(tm, meta)
                if isinstance(snap, dict):
                    plan['_snapshot_payload'] = snap
    boss.close_windows_no_confirm([matched])
    res: dict[str, Any] = {'ok': True, 'closed_window_id': wid}
    if plan is not None:
        res['_close_kill_plan'] = plan
    return res


def _op_close_finish(boss: Any, wid: int) -> None:
    w = (getattr(boss, 'window_id_map', None) or {}).get(wid)
    if w is not None and not getattr(w, 'destroyed', False):
        boss.close_windows_no_confirm([w])


def _op_close(boss: Any, bound_host: str, req: dict[str, Any]) -> dict[str, Any]:
    res = _op_close_prepare(boss, bound_host, req, defer_managed_close=False)
    plan = res.pop('_close_kill_plan', None)
    if isinstance(plan, dict) and res.get('ok'):
        def _on_bg_kill_done(kres: Any, kexc: BaseException | None, _p: dict[str, Any] = plan) -> None:
            if kexc is not None:
                mainthread._log_error(f"kitty_mux.ctl_server close kill {_p.get('session')!r} error: {kexc}")
            elif isinstance(kres, tuple) and not kres[0] and len(kres) > 1 and kres[1]:
                mainthread._log_error(f"kitty_mux.ctl_server close kill {_p.get('session')!r} failed: {kres[1]}")

        mainthread.run_async(
            lambda _p=plan: _execute_close_kill_plan(None, _p),
            _on_bg_kill_done,
            name='kitty-mux-ctl-close-kill',
        )
    return res


def _fallback_handle_user_var_change(boss: Any, tab: Any, w: Any, key: str, val: str) -> None:
    """Pure-Python fallback for `_op_set_var` when Kitty's `watcher` module is unavailable (e.g. System Python 3.9)."""
    if key == 'remote_cwd' and val.strip():
        ctx = telemetry.detect_remote_context(w)
        if ctx.get('host') and ctx.get('session'):
            telemetry.note_session_cwd(ctx['host'], ctx['session'], val)


def _mark_all_tab_bars_dirty(boss: Any, fallback_tm: Any = None) -> None:
    seen: set[int] = set()
    for tmi in getattr(boss, 'all_tab_managers', ()) or ():
        if tmi is None:
            continue
        seen.add(id(tmi))
        with suppress(Exception):
            tmi.mark_tab_bar_dirty()
    if fallback_tm is not None and id(fallback_tm) not in seen:
        with suppress(Exception):
            fallback_tm.mark_tab_bar_dirty()


def _op_set_var(boss: Any, bound_host: str, req: dict[str, Any]) -> dict[str, Any]:
    caller_sess = str(req.get('caller_session') or req.get('session') or '').strip()
    key = str(req.get('key') or '').strip()
    raw_val = req.get('value')
    val = '' if raw_val is None else str(raw_val)
    target = str(req.get('target') or caller_sess or '').strip()
    if not key:
        return {'ok': False, 'error': 'missing key'}
    if not registry.is_ctl_writable_var(key):
        return {'ok': False, 'error': f'key {key!r} is not writable via set_var'}
    if not target:
        return {'ok': False, 'error': 'missing target session or window id'}
    found = _resolve_target_window(boss, bound_host, target, include_workspace_names=False)
    if found is None:
        return {'ok': False, 'error': f'target {target!r} not found on host {bound_host}'}
    tm, t, w = found
    uv = getattr(w, 'user_vars', None)
    if isinstance(uv, dict):
        if val:
            uv[key] = val
        else:
            uv.pop(key, None)
    if key in _MANIFEST_PERSISTED_VARS:
        ws_meta = shpool_state.get_workspace_for_window(w)
        os_wid = getattr(tm, 'os_window_id', None)
        if os_wid is None:
            os_wid = registry.os_window_id_for_window(w)
        sname = (
            (ws_meta.get('session_name') if ws_meta else None)
            or shpool_state.window_session_name(w)
            or None
        )
        if os_wid is not None:
            with suppress(Exception):
                ws_sync.schedule_save(boss, os_wid, session_name=sname)
        elif ws_meta and not ws_meta.get('detached') and not ws_meta.get('detaching'):
            with suppress(Exception):
                ws_sync.schedule_save(
                    boss,
                    None,
                    host=str(ws_meta.get('host') or ''),
                    ws_id=str(ws_meta.get('ws_id') or ''),
                )
    # P0-4: Route through watcher.handle_user_var_change so kmux-ctl set-var triggers
    # notifications, attach-grace suppression, alert clearing, and cross-OS-window redraws.
    watcher_mod = sys.modules.get('kitty_mux.watcher')
    if watcher_mod is None:
        with suppress(ImportError):
            from . import watcher as watcher_mod
    if watcher_mod is not None and hasattr(watcher_mod, 'handle_user_var_change'):
        with suppress(Exception):
            watcher_mod.handle_user_var_change(boss, w, key, val, from_ctl=True)
    else:
        _fallback_handle_user_var_change(boss, t, w, key, val)
    _mark_all_tab_bars_dirty(boss, fallback_tm=tm)
    ident = registry.resolve_pane_identity(w) or {}
    return {'ok': True, 'window_id': w.id, 'key': key, 'session': (ident.get('session') or '').strip()}


def _validate_screenshot_request(req: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    target = str(req.get('target') or '').strip()
    include_tab_bar = bool(req.get('include_tab_bar'))
    raw_scope = str(req.get('scope') or '').strip().lower()
    if raw_scope not in ('', 'pane', 'tab'):
        return (None, f'invalid scope {raw_scope!r} (expected pane or tab)')
    scope = 'tab' if (include_tab_bar or bool(req.get('tab')) or raw_scope == 'tab') else 'pane'
    focus = bool(req.get('focus'))

    max_width: int | None = None
    raw_mw = req.get('max_width')
    if raw_mw is not None and raw_mw != '':
        if isinstance(raw_mw, bool):
            return (None, 'max_width must be an integer')
        try:
            mw_i = int(raw_mw)
        except (ValueError, TypeError):
            return (None, 'max_width must be an integer')
        if mw_i < 16 or mw_i > 16384:
            return (None, 'max_width must be between 16 and 16384')
        max_width = mw_i

    scale: float | None = None
    raw_sc = req.get('scale')
    if raw_sc is not None and raw_sc != '':
        if isinstance(raw_sc, bool):
            return (None, 'scale must be a number')
        try:
            sc_f = float(raw_sc)
        except (ValueError, TypeError):
            return (None, 'scale must be a number')
        if not math.isfinite(sc_f) or sc_f < 0.05 or sc_f > 4.0:
            return (None, 'scale must be between 0.05 and 4.0')
        scale = sc_f

    timeout = DEFAULT_SCREENSHOT_TIMEOUT_SECS
    raw_to = req.get('timeout')
    if raw_to is not None and raw_to != '':
        if isinstance(raw_to, bool):
            return (None, 'timeout must be a number')
        try:
            to_f = float(raw_to)
        except (ValueError, TypeError):
            return (None, 'timeout must be a number')
        if not math.isfinite(to_f) or to_f <= 0:
            return (None, 'timeout must be a positive number')
        timeout = max(1.0, min(MAX_SCREENSHOT_TIMEOUT_SECS, to_f))

    return (
        {
            'target': target,
            'scope': scope,
            'include_tab_bar': include_tab_bar,
            'focus': focus,
            'max_width': max_width,
            'scale': scale,
            'timeout': timeout,
        },
        '',
    )


def _encode_rgba_png(pixels: bytes, width: int, height: int) -> bytes:
    """Encode bottom-up 32-bit RGBA framebuffer bytes from Kitty into a PNG."""
    try:
        from kitty.fast_data_types import png_from_32bit_rgba_data
        return bytes(png_from_32bit_rgba_data(pixels, width, height, True))
    except ImportError:
        pass
    import zlib
    stride = width * 4
    rows = [b'\x00' + pixels[y * stride:(y + 1) * stride] for y in range(height - 1, -1, -1)]
    raw = b''.join(rows)

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack('>I', len(data)) + ctype + data + struct.pack('>I', crc)

    ihdr = struct.pack('>IIBBBBB', width, height, 8, 6, 0, 0, 0)
    return (
        b'\x89PNG\r\n\x1a\n'
        + _chunk(b'IHDR', ihdr)
        + _chunk(b'IDAT', zlib.compress(raw, 6))
        + _chunk(b'IEND', b'')
    )


def _compute_scaled_size(
    width: int,
    height: int,
    *,
    scale: float | None = None,
    max_width: int | None = None,
) -> tuple[int, int]:
    """Compute aspect-preserving target dimensions for screenshot resizing."""
    factor = float(scale) if scale is not None else 1.0
    if max_width is not None and width * factor > max_width:
        factor = float(max_width) / float(width)
    dst_w = max(1, int(round(width * factor)))
    dst_h = max(1, int(round(height * factor)))
    return (dst_w, dst_h)


def _png_dimensions(png_bytes: bytes) -> tuple[int, int] | None:
    if len(png_bytes) >= 24 and png_bytes[:8] == b'\x89PNG\r\n\x1a\n' and png_bytes[12:16] == b'IHDR':
        w, h = struct.unpack('>II', png_bytes[16:24])
        if w > 0 and h > 0:
            return (w, h)
    return None


def _scale_rgba_nearest(pixels: bytes, src_w: int, src_h: int, dst_w: int, dst_h: int) -> bytes:
    """Zero-dependency pure-Python nearest-neighbor fallback on bottom-up RGBA buffers."""
    src_stride = src_w * 4
    mv = memoryview(pixels)
    x_offsets = [min(src_w - 1, (x * src_w) // dst_w) * 4 for x in range(dst_w)]
    out = bytearray(dst_w * dst_h * 4)
    out_pos = 0
    for y in range(dst_h):
        sy = min(src_h - 1, (y * src_h) // dst_h)
        row = mv[sy * src_stride:(sy + 1) * src_stride]
        for xo in x_offsets:
            out[out_pos:out_pos + 4] = row[xo:xo + 4]
            out_pos += 4
    return bytes(out)


def _resize_screenshot_png(
    png_bytes: bytes,
    pixels: bytes,
    src_w: int,
    src_h: int,
    dst_w: int,
    dst_h: int,
) -> tuple[bytes, int, int]:
    """Resize PNG cleanly preserving aspect ratio (`sips` on macOS, Pillow/ImageMagick, or RGBA fallback)."""
    if dst_w == src_w and dst_h == src_h:
        return (png_bytes, src_w, src_h)

    if sys.platform == 'darwin':
        sips_bin = '/usr/bin/sips' if os.path.isfile('/usr/bin/sips') else (shutil.which('sips') or '')
        if sips_bin:
            try:
                with tempfile.TemporaryDirectory(prefix='kmux-shot-') as td:
                    os.chmod(td, 0o700)
                    src_p = os.path.join(td, 'src.png')
                    dst_p = os.path.join(td, 'dst.png')
                    with open(src_p, 'wb') as f:
                        f.write(png_bytes)
                    res = subprocess.run(
                        [sips_bin, '--resampleHeightWidth', str(dst_h), str(dst_w), src_p, '--out', dst_p],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        timeout=10.0,
                        check=False,
                    )
                    if res.returncode == 0 and os.path.isfile(dst_p):
                        with open(dst_p, 'rb') as f:
                            resized = f.read()
                        dims = _png_dimensions(resized)
                        if dims is not None:
                            return (resized, dims[0], dims[1])
            except Exception:
                pass

    for tool in ('magick', 'convert'):
        tool_bin = shutil.which(tool)
        if not tool_bin:
            continue
        try:
            with tempfile.TemporaryDirectory(prefix='kmux-shot-') as td:
                os.chmod(td, 0o700)
                src_p = os.path.join(td, 'src.png')
                dst_p = os.path.join(td, 'dst.png')
                with open(src_p, 'wb') as f:
                    f.write(png_bytes)
                res = subprocess.run(
                    [tool_bin, src_p, '-resize', f'{dst_w}x{dst_h}!', dst_p],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=10.0,
                    check=False,
                )
                if res.returncode == 0 and os.path.isfile(dst_p):
                    with open(dst_p, 'rb') as f:
                        resized = f.read()
                    dims = _png_dimensions(resized)
                    if dims is not None:
                        return (resized, dims[0], dims[1])
        except Exception:
            pass

    scaled_rgba = _scale_rgba_nearest(pixels, src_w, src_h, dst_w, dst_h)
    return (_encode_rgba_png(scaled_rgba, dst_w, dst_h), dst_w, dst_h)


def _switch_tab_for_screenshot(boss: Any, tm: Any, tab: Any, os_wid: int, *, silent: bool) -> None:
    """Activate ``tab`` inside ``tm`` (silently when ``silent=True`` to avoid focus/history churn)."""
    tabs = list(getattr(tm, 'tabs', ()) or ())
    idx = tabs.index(tab)
    visible_before: bool | None = None
    if silent:
        with suppress(Exception):
            from kitty.fast_data_types import is_tab_bar_visible
            visible_before = bool(is_tab_bar_visible(os_wid))
        if hasattr(tm, '_set_active_tab'):
            tm._set_active_tab(idx, store_in_history=False)
            with suppress(Exception):
                tab.relayout_borders()
        else:
            tm.set_active_tab(tab)
    else:
        tm.set_active_tab(tab)
    with suppress(Exception):
        shpool_state.sync_tab_bar_filter(boss)
    if (
        silent
        and visible_before is not None
        and hasattr(tm, 'tab_bar_should_be_visible')
        and not getattr(tm, 'tab_bar_hidden', False)
        and visible_before != bool(tm.tab_bar_should_be_visible)
    ):
        with suppress(Exception):
            tm.layout_tab_bar()
        with suppress(Exception):
            tm.resize(only_tabs=True)
    with suppress(Exception):
        if hasattr(tm, 'update_tab_bar_data'):
            tm.update_tab_bar_data()
    with suppress(Exception):
        tm.mark_tab_bar_dirty()
    with suppress(Exception):
        from kitty.fast_data_types import mark_os_window_dirty
        mark_os_window_dirty(os_wid)


def _op_screenshot_start(
    boss: Any,
    bound_host: str,
    parsed: dict[str, Any],
    req: dict[str, Any],
    capture_box: dict[str, Any],
    done_event: threading.Event,
    *,
    caller_host: str = '',
) -> dict[str, Any]:
    """Resolve target, switch tab/pane if inactive, and enqueue Kitty GPU thumbnail readback."""
    req_thumb = getattr(boss, 'request_thumbnail', None)
    if not callable(req_thumb):
        return {'ok': False, 'error': 'this Kitty version does not support in-process screenshots'}

    eff_caller = caller_host or bound_host
    target = parsed['target']
    if target:
        found = _resolve_target_window(boss, bound_host, target, include_workspace_names=True)
        if found is None:
            return {'ok': False, 'error': f'target {target!r} not found on host {bound_host}'}
    else:
        found = _find_caller_context(
            boss,
            bound_host,
            caller_token=str(req.get('caller_token') or '').strip(),
            caller_wid=_parse_caller_wid(req),
            caller_session=str(req.get('caller_session') or req.get('session') or '').strip(),
            caller_ws_id=str(req.get('caller_ws_id') or '').strip(),
            allow_fallback=True,
            allow_ws_id_fallback=True,
            include_ephemeral_panels=True,
        )
        if found is None:
            return {'ok': False, 'error': f'no attached pane found on host {bound_host}'}

    tm, t, w = found
    if getattr(w, 'destroyed', False):
        return {'ok': False, 'error': 'target pane is closed'}
    tm_tabs = list(getattr(tm, 'tabs', ()) or ())
    if t not in tm_tabs:
        return {'ok': False, 'error': 'target tab is no longer open'}

    os_wid = getattr(tm, 'os_window_id', None)
    if os_wid is None:
        os_wid = getattr(w, 'os_window_id', None)
    os_map = getattr(boss, 'os_window_map', None)
    if os_wid is None or (isinstance(os_map, dict) and os_wid not in os_map):
        return {'ok': False, 'error': 'target OS window is not open'}

    scope = parsed['scope']
    include_tab_bar = bool(parsed['include_tab_bar'])
    if scope == 'tab' and eff_caller != 'local':
        for pw in getattr(t, 'windows', ()) or ():
            if getattr(pw, 'destroyed', False):
                continue
            pw_host = _window_host(pw) or 'local'
            if _host_matches(pw_host, bound_host) or _host_matches(pw_host, eff_caller):
                continue
            if mux_config.is_ctl_cross_host_allowed(eff_caller, pw_host, 'screenshot'):
                continue
            return {
                'ok': False,
                'error': 'cannot capture mixed-host tab from remote host; capture a pane without --tab',
            }

    keep_focus = bool(parsed['focus'])
    prev_tab = getattr(tm, 'active_tab', None)
    prev_win = getattr(t, 'active_window', None)
    need_tab_switch = (prev_tab is not t)
    need_win_switch = (scope == 'pane' and not bool(getattr(w, 'is_visible_in_layout', True)))
    need_restore = (need_tab_switch or need_win_switch) and not keep_focus
    used_silent_guard = False
    prev_history: list[Any] | None = None
    if need_restore and need_tab_switch and not hasattr(tm, '_set_active_tab'):
        raw_hist = getattr(tm, 'active_tab_history', None)
        if isinstance(raw_hist, list):
            prev_history = list(raw_hist)

    restored = [False]

    def _restore_once() -> None:
        if restored[0]:
            return
        restored[0] = True
        try:
            if need_restore:
                if need_win_switch and prev_win is not None and not getattr(prev_win, 'destroyed', False):
                    cur_wins = list(getattr(t, 'windows', ()) or ())
                    if prev_win in cur_wins:
                        with suppress(Exception):
                            t.set_active_window(prev_win, for_keep_focus=prev_win)
                if need_tab_switch and prev_tab is not None:
                    cur_tabs = list(getattr(tm, 'tabs', ()) or ())
                    if prev_tab in cur_tabs:
                        with suppress(Exception):
                            _switch_tab_for_screenshot(boss, tm, prev_tab, os_wid, silent=True)
                        if prev_history is not None:
                            hist = getattr(tm, 'active_tab_history', None)
                            if isinstance(hist, list):
                                hist[:] = prev_history
        finally:
            if used_silent_guard:
                _STORE.screenshot_switch_depth = max(0, int(getattr(_STORE, 'screenshot_switch_depth', 0) or 0) - 1)

    if need_tab_switch or need_win_switch:
        if need_restore:
            _STORE.screenshot_switch_depth = int(getattr(_STORE, 'screenshot_switch_depth', 0) or 0) + 1
            used_silent_guard = True
        try:
            if need_tab_switch:
                _switch_tab_for_screenshot(boss, tm, t, os_wid, silent=need_restore)
            if need_win_switch:
                if need_restore:
                    try:
                        t.set_active_window(w, for_keep_focus=prev_win)
                    except TypeError:
                        t.set_active_window(w)
                else:
                    t.set_active_window(w)
                with suppress(Exception):
                    from kitty.fast_data_types import mark_os_window_dirty
                    mark_os_window_dirty(os_wid)
        except Exception as err:
            _restore_once()
            return {'ok': False, 'error': f'failed to activate target for screenshot: {err}'}

    # Always use `no_scaling=True` (Kitty's full-res screenshot path); `no_scaling=False`
    # uses Kitty's drag-thumbnail path which flips Y and clamps height for drag icons.
    target_window_id = int(w.id) if scope == 'pane' else 0
    thumb_kwargs: dict[str, Any] = {
        'window_id': target_window_id,
        'include_tab_bar': include_tab_bar,
        'no_scaling': True,
    }

    def _on_thumbnail(cb_os_wid: int, cb_wid: int, pixels: bytes, width: int, height: int) -> None:
        try:
            _restore_once()
            capture_box['pixels'] = pixels
            capture_box['width'] = int(width or 0)
            capture_box['height'] = int(height or 0)
        except Exception as err:
            capture_box['error'] = str(err)
        finally:
            done_event.set()

    try:
        req_thumb(os_wid, _on_thumbnail, **thumb_kwargs)
    except Exception as err:
        _restore_once()
        return {'ok': False, 'error': f'request_thumbnail failed: {err}'}

    capture_box['restore_fn'] = _restore_once
    ident = registry.resolve_pane_identity(w) or {}
    return {
        'ok': True,
        'window_id': int(w.id),
        'tab_id': int(getattr(t, 'id', 0) or 0),
        'os_window_id': int(os_wid),
        'session': (ident.get('session') or '').strip(),
        'scope': scope,
        'include_tab_bar': include_tab_bar,
        'was_inactive': bool(need_tab_switch or need_win_switch),
    }


def _handle_screenshot_conn(
    boss: Any,
    bound_host: str,
    req: dict[str, Any],
    *,
    caller_host: str = '',
) -> dict[str, Any]:
    """Run an asynchronous GPU screenshot capture from a ctl_server worker thread."""
    parsed, err = _validate_screenshot_request(req)
    if parsed is None:
        return {'ok': False, 'error': err}

    shot_timeout = float(parsed['timeout'])
    lock = getattr(_STORE, 'screenshot_lock', None)
    if lock is None:
        lock = threading.Lock()
        _STORE.screenshot_lock = lock
    if not lock.acquire(timeout=min(shot_timeout, 15.0)):
        return {'ok': False, 'error': 'another screenshot is already in progress'}
    try:
        capture_box: dict[str, Any] = {}
        done_event = threading.Event()
        ok, start_res = _run_on_main_thread(
            boss,
            lambda b: _op_screenshot_start(
                b,
                bound_host,
                parsed,
                req,
                capture_box,
                done_event,
                caller_host=caller_host,
            ),
            timeout=MAIN_THREAD_TIMEOUT_SECS,
        )
        if not ok:
            return {'ok': False, 'error': str(start_res)}
        if not isinstance(start_res, dict) or not start_res.get('ok'):
            return start_res if isinstance(start_res, dict) else {'ok': False, 'error': 'screenshot failed'}

        if not done_event.wait(timeout=shot_timeout):
            restore_fn = capture_box.get('restore_fn')
            if callable(restore_fn):
                _run_on_main_thread(boss, lambda _b: restore_fn(), timeout=MAIN_THREAD_TIMEOUT_SECS)
            return {'ok': False, 'error': 'screenshot timed out (OS window may be minimized or hidden)'}

        if capture_box.get('error'):
            return {'ok': False, 'error': str(capture_box['error'])}

        pixels = capture_box.get('pixels') or b''
        width = int(capture_box.get('width') or 0)
        height = int(capture_box.get('height') or 0)
        if not pixels or width <= 0 or height <= 0:
            return {'ok': False, 'error': 'failed to capture screenshot (OS window may have been closed or hidden)'}
        if len(pixels) < width * height * 4:
            return {'ok': False, 'error': 'incomplete screenshot pixel buffer'}

        try:
            png_bytes = _encode_rgba_png(pixels, width, height)
            if parsed['scale'] is not None or parsed['max_width'] is not None:
                dst_w, dst_h = _compute_scaled_size(
                    width,
                    height,
                    scale=parsed['scale'],
                    max_width=parsed['max_width'],
                )
                png_bytes, width, height = _resize_screenshot_png(
                    png_bytes,
                    pixels,
                    width,
                    height,
                    dst_w,
                    dst_h,
                )
        except Exception as enc_err:
            return {'ok': False, 'error': f'failed to encode PNG: {enc_err}'}

        return {
            'ok': True,
            'mime': 'image/png',
            'width': width,
            'height': height,
            'bytes': len(png_bytes),
            'window_id': start_res['window_id'],
            'tab_id': start_res['tab_id'],
            'os_window_id': start_res['os_window_id'],
            'session': start_res['session'],
            'scope': start_res['scope'],
            'include_tab_bar': start_res['include_tab_bar'],
            'was_inactive': start_res['was_inactive'],
            'png_b64': base64.b64encode(png_bytes).decode('ascii'),
        }
    finally:
        lock.release()


def _can_use_os_panel() -> bool:
    """Return True iff Kitty's in-process ``--type=os-panel`` layer-shell is live and supported."""
    try:
        from kitty.fast_data_types import get_boss, is_layer_shell_supported
        if get_boss() is None:
            return False
        return bool(is_layer_shell_supported())
    except Exception:
        return False


def _resolve_overlay_dim(
    spec: int | str | None,
    *,
    default: int,
    win_size: int,
    measured_win: bool,
    min_val: int,
    max_val: int,
    win_cap_margin: int = 0,
) -> int:
    if spec is None:
        return default
    if isinstance(spec, str) and spec.endswith('%'):
        pct = float(spec[:-1])
        raw = int(round(win_size * (pct / 100.0)))
    elif isinstance(spec, int) and not isinstance(spec, bool):
        raw = spec
    else:
        return default
    hi = max_val
    if measured_win:
        hi = min(max_val, max(min_val, win_size - win_cap_margin))
    return max(min_val, min(hi, raw))


def _compute_overlay_panel_size(os_wid: int | None, req: dict[str, Any]) -> tuple[int, int]:
    """Return ``(columns, lines)`` sized from explicit specs or proportionally to the originating OS window."""
    req_cols, _ = _extract_overlay_dim_spec(req or {}, 'columns', 'width')
    req_lines, _ = _extract_overlay_dim_spec(req or {}, 'lines', 'height')
    win_cols = 150
    win_rows = 46
    measured_cols = False
    measured_rows = False
    if os_wid is not None:
        with suppress(Exception):
            from kitty.fast_data_types import get_os_window_size
            sz = get_os_window_size(os_wid) or {}
            w_raw = float(sz.get('width') or 0)
            h_raw = float(sz.get('height') or 0)
            cw = float(sz.get('cell_width') or 0)
            ch = float(sz.get('cell_height') or 0)
            # On macOS, get_os_window_size width/height are in logical points while
            # cell_width/cell_height are in backing pixels (scaled by xscale/yscale).
            if sys.platform == 'darwin':
                w_raw *= float(sz.get('xscale') or 1.0)
                h_raw *= float(sz.get('yscale') or 1.0)
            if w_raw > 0 and cw > 0:
                win_cols = max(_OVERLAY_MIN_COLS, int(w_raw / cw))
                measured_cols = True
            if h_raw > 0 and ch > 0:
                win_rows = max(_OVERLAY_MIN_LINES, int(h_raw / ch))
                measured_rows = True
    default_cols = max(96, min(220, int(round(max(60, win_cols) * 0.90))))
    default_lines = max(28, min(88, int(round(max(20, win_rows) * 0.88))))
    cols = _resolve_overlay_dim(
        req_cols,
        default=default_cols,
        win_size=win_cols,
        measured_win=measured_cols,
        min_val=_OVERLAY_MIN_COLS,
        max_val=_OVERLAY_MAX_COLS,
    )
    lines = _resolve_overlay_dim(
        req_lines,
        default=default_lines,
        win_size=win_rows,
        measured_win=measured_rows,
        min_val=_OVERLAY_MIN_LINES,
        max_val=_OVERLAY_MAX_LINES,
        win_cap_margin=1,
    )
    return (cols, lines)


def build_overlay_panel_opts(
    boss: Any,
    orig_win: Any,
    os_wid: int | None,
    req: dict[str, Any] | None = None,
) -> tuple[list[str], int | None]:
    """Return `(panel_opts, return_os_wid)` for Kitty `--os-panel` / `layer_shell_config_from_panel_opts`."""
    cols, lines = _compute_overlay_panel_size(os_wid, req or {})
    # Reserve 1 extra row for the minimal 1-line overlay modal footer bar.
    panel_lines = min(92, lines + 1)
    placed_os_wid, placement = panel_proto.compute_centered_panel_placement(
        boss, cols, panel_lines, window=orig_win
    )
    return_os_wid = placed_os_wid if placed_os_wid is not None else os_wid
    edge = str(placement.get('edge') or 'center-sized')
    opts: list[str] = [
        f'edge={edge}',
        'layer=overlay',
        'focus-policy=exclusive',
        f'lines={panel_lines}',
        f'columns={cols}',
    ]
    if edge == 'none':
        opts.extend([
            f"margin-left={int(placement.get('margin_left', 0))}",
            f"margin-top={int(placement.get('margin_top', 0))}",
            'margin-right=0',
            'margin-bottom=0',
        ])
        out_name = str(placement.get('output_name') or '').strip()
        if out_name:
            opts.append(f'output-name={out_name}')
    return (opts, return_os_wid)


def _build_overlay_panel_launch_args(
    boss: Any,
    orig_win: Any,
    os_wid: int | None,
    req: dict[str, Any],
) -> list[str]:
    panel_opts, return_os_wid = build_overlay_panel_opts(boss, orig_win, os_wid, req)
    args: list[str] = ['--type=os-panel']
    for opt in panel_opts:
        args.extend(['--os-panel', opt])
    args.extend([
        '--var=kmux_ephemeral_panel=1',
        '--var=kmux_overlay_bar=1',
        '--var=kmux_aux_pane=1',
    ])
    if return_os_wid is not None:
        args.append(f'--var=kmux_return_os_wid={int(return_os_wid)}')
    if getattr(orig_win, 'id', None) is not None:
        args.append(f'--var=kmux_caller_wid={int(orig_win.id)}')
    return args


def _invoke_kitty_launch(
    boss: Any,
    launch_args: list[str],
    *,
    op: str,
    target_tab: Any,
    orig_win: Any,
    use_os_panel: bool = False,
    child_death_callback: Any = None,
) -> Any:
    """Launch via `kitty.launch.launch()` directly so Kitty 0.51 returns the Window object."""
    try:
        from kitty.launch import launch as kitty_launch, parse_launch_args
    except ImportError:
        return boss.launch(*launch_args)
    spec = parse_launch_args(launch_args)
    pin_to_tab = (op in ('split', 'overlay')) and not use_os_panel
    kwargs: dict[str, Any] = {
        'target_tab': (target_tab if pin_to_tab else None),
        'force_target_tab': pin_to_tab,
        'rc_from_window': orig_win,
    }
    if child_death_callback is not None:
        kwargs['child_death_callback'] = child_death_callback
    try:
        new_win = kitty_launch(boss, spec.opts, spec.args, **kwargs)
    except TypeError:
        if 'child_death_callback' in kwargs:
            kwargs.pop('child_death_callback', None)
            new_win = kitty_launch(boss, spec.opts, spec.args, **kwargs)
        else:
            raise
    if child_death_callback is not None and 'child_death_callback' in kwargs:
        if new_win is not None and getattr(getattr(new_win, 'child', None), 'pid', None):
            with suppress(Exception):
                setattr(child_death_callback, '_kmux_pid_monitored', True)
    return new_win


def _window_group_id(tab: Any, win: Any) -> int | None:
    if win is None:
        return None
    windows = getattr(tab, 'windows', None)
    group_for = getattr(windows, 'group_for_window', None)
    if callable(group_for):
        with suppress(Exception):
            wg = group_for(win)
            if wg is not None and getattr(wg, 'id', None) is not None:
                return int(wg.id)
    wid = getattr(win, 'id', None)
    return int(wid) if wid is not None else None


def _is_auto_sized_aux_window(win: Any) -> bool:
    if win is None or getattr(win, 'destroyed', False):
        return False
    uv = getattr(win, 'user_vars', None) or {}
    return uv.get('kmux_aux_pane') == '1' or bool(str(uv.get('kmux_aux_role') or '').strip())


def _group_has_auto_sized_aux(tab: Any, gid: int) -> bool:
    for w in getattr(tab, 'windows', ()) or ():
        if getattr(w, 'destroyed', False):
            continue
        if _window_group_id(tab, w) == gid and _is_auto_sized_aux_window(w):
            return True
    return False


def _pair_axis_span(root: Any, target: Any, axis_horizontal: bool) -> float:
    """Return fraction of the full tab along `axis_horizontal` spanned by `target`."""
    if root is None or target is None or root is target:
        return 1.0

    def _walk(node: Any, span: float) -> float | None:
        if node is target:
            return span
        if node is None or isinstance(node, int):
            return None
        b = float(getattr(node, 'bias', 0.5) or 0.5)
        same = bool(getattr(node, 'horizontal', False)) == axis_horizontal
        res = _walk(getattr(node, 'one', None), span * b if same else span)
        if res is not None:
            return res
        return _walk(getattr(node, 'two', None), span * (1.0 - b) if same else span)

    found = _walk(root, 1.0)
    return found if (found is not None and found > 1e-6) else 1.0


def _tab_total_cells(tab: Any, is_horizontal: bool) -> int:
    layout = getattr(tab, 'current_layout', None)
    if layout is None:
        return 0
    windows = getattr(tab, 'windows', None)
    try:
        set_dims = getattr(layout, '_set_dimensions', None)
        if callable(set_dims) and windows is not None:
            set_dims(windows)
            from kitty.layout.base import lgd
            cell_px = int(getattr(lgd, 'cell_width' if is_horizontal else 'cell_height', 0) or 0)
            central = getattr(lgd, 'central', None)
            total_px = int(getattr(central, 'width' if is_horizontal else 'height', 0) or 0) if central is not None else 0
            if cell_px > 0 and total_px > 0:
                return max(1, total_px // cell_px)
    except Exception:
        pass
    try:
        inc = float(layout.bias_increment_for_cell(windows, is_horizontal))
        if inc > 0:
            return max(1, int(round(1.0 / inc)))
    except Exception:
        pass
    return 0


def _window_cells(win: Any, is_horizontal: bool) -> int:
    screen = getattr(win, 'screen', None)
    if screen is None:
        return 0
    return int(getattr(screen, 'columns' if is_horizontal else 'lines', 0) or 0)


def _parse_tab_bias_spec(win: Any) -> tuple[bool, float] | None:
    if win is None or getattr(win, 'destroyed', False):
        return None
    uv = getattr(win, 'user_vars', None) or {}
    for key, is_horiz in (('kmux_tab_bias_h', False), ('kmux_tab_bias_w', True)):
        raw = str(uv.get(key) or '').strip()
        if not raw:
            continue
        try:
            pct = float(raw)
        except (ValueError, TypeError):
            continue
        if math.isfinite(pct) and 0.0 < pct < 100.0:
            return (is_horiz, max(_TAB_BIAS_MIN, min(_TAB_BIAS_MAX, pct / 100.0)))
    return None


def _set_pair_child_tab_fraction(
    tab: Any,
    pair: Any,
    child_is_one: bool,
    win: Any,
    *,
    pair_span: float,
    target_frac: float,
    is_horizontal: bool,
) -> tuple[bool, int]:
    """Adjust `pair.bias` so `win` occupies `target_frac` of the full tab along `is_horizontal`."""
    raw_child_frac = target_frac / max(1e-6, pair_span)
    clamped = max(_TAB_BIAS_MIN, min(_TAB_BIAS_MAX, raw_child_frac))
    new_bias = clamped if child_is_one else (1.0 - clamped)
    old_bias = float(getattr(pair, 'bias', 0.5) or 0.5)
    if getattr(tab, 'allow_relayouts', True) is False:
        changed = abs(new_bias - old_bias) >= 1e-4
        if changed:
            pair.bias = new_bias
        return (changed, 0)

    total_cells = _tab_total_cells(tab, is_horizontal)
    cur_cells = _window_cells(win, is_horizontal)
    target_cells = max(2, int(round(total_cells * target_frac))) if total_cells > 0 else 0
    if target_cells > 0 and cur_cells == target_cells:
        return (False, cur_cells)

    changed = False
    # Only jump to the analytic ratio when we have no cell reading yet or are >2 cells off;
    # for 1-2 cell differences, fine-tune directly from `old_bias` to avoid resetting past
    # border-compensated bias (which would cause a 2-step relayout flicker).
    if (target_cells <= 0 or cur_cells <= 0 or abs(cur_cells - target_cells) > 2) and abs(new_bias - old_bias) >= 1e-4:
        pair.bias = new_bias
        changed = True
        with suppress(Exception):
            tab.relayout()
        cur_cells = _window_cells(win, is_horizontal)

    if target_cells > 0 and cur_cells > 0:
        pair_cells = max(1.0, total_cells * pair_span)
        for _ in range(3):
            cur_cells = _window_cells(win, is_horizontal)
            if cur_cells <= 0 or cur_cells == target_cells:
                break
            delta_cells = target_cells - cur_cells
            delta_bias = delta_cells / pair_cells
            if not child_is_one:
                delta_bias = -delta_bias
            prev_bias = float(pair.bias)
            cand_bias = max(_TAB_BIAS_MIN, min(_TAB_BIAS_MAX, prev_bias + delta_bias))
            if abs(cand_bias - prev_bias) < 1e-4:
                break
            pair.bias = cand_bias
            with suppress(Exception):
                tab.relayout()
            changed = True
            after_cells = _window_cells(win, is_horizontal)
            if after_cells == cur_cells:
                pair.bias = prev_bias
                with suppress(Exception):
                    tab.relayout()
                break
            if after_cells == target_cells:
                cur_cells = after_cells
                break
            if abs(after_cells - target_cells) >= abs(cur_cells - target_cells):
                if abs(after_cells - target_cells) > abs(cur_cells - target_cells):
                    pair.bias = (prev_bias + cand_bias) * 0.5
                    with suppress(Exception):
                        tab.relayout()
                cur_cells = _window_cells(win, is_horizontal)
                break
            cur_cells = after_cells

    return (changed, _window_cells(win, is_horizontal))


def _record_tab_bias_state(
    tab: Any,
    win: Any,
    is_horizontal: bool,
    *,
    pair_span: float,
    applied_cells: int,
    manual_override: bool = False,
) -> None:
    wid = getattr(win, 'id', None)
    if wid is None:
        return
    live_wins = [w for w in (getattr(tab, 'windows', ()) or ()) if not getattr(w, 'destroyed', False)]
    _STORE.tab_bias_state[int(wid)] = {
        'last_applied_cells': int(applied_cells),
        'last_total_cells': _tab_total_cells(tab, is_horizontal),
        'last_win_count': len(live_wins),
        'last_pair_span': float(pair_span),
        'manual_override': bool(manual_override),
    }


def _apply_tab_bias_split(
    tab: Any,
    orig_win: Any,
    new_win: Any,
    *,
    direction: str,
    bias: float,
    edge: str = '',
) -> bool:
    """Place `new_win` adjacent to `orig_win` with `bias`% of full tab size along the split axis.

    When `edge` is empty and `orig_win` sits at the corresponding side of a same-axis parent
    `Pair` (e.g. a top drawer above sibling panes), rotates `((orig, new), rest)` into
    `(orig, (new, rest))` so `orig_win` keeps its exact size and `new_win` spans full width/height
    right beside `orig_win` at `bias`% of the full tab.
    """
    global _IN_TAB_BIAS_SYNC
    axis_horizontal = direction in ('left', 'right', 'vsplit')
    after = direction in ('down', 'right', 'hsplit', 'vsplit')
    target_frac = max(_TAB_BIAS_MIN, min(_TAB_BIAS_MAX, float(bias) / 100.0))

    relayout_paused = getattr(tab, 'allow_relayouts', True) is False
    if edge in ('top', 'bottom', 'left', 'right'):
        _IN_TAB_BIAS_SYNC = True
        try:
            with suppress(Exception):
                tab.set_active_window(new_win)
                tab.layout_action('move_to_screen_edge', (edge,))
                tab.layout_action('bias', (f'{bias:g}',))
            layout = getattr(tab, 'current_layout', None)
            pairs_root = getattr(layout, 'pairs_root', None) if getattr(layout, 'name', '') == 'splits' else None
            new_gid = _window_group_id(tab, new_win)
            pair = pairs_root.pair_for_window(new_gid) if (pairs_root is not None and new_gid is not None and hasattr(pairs_root, 'pair_for_window')) else None
            if pair is not None and bool(getattr(pair, 'horizontal', False)) == axis_horizontal and pair.one is not None and pair.two is not None:
                pair_span = _pair_axis_span(pairs_root, pair, axis_horizontal)
                _, applied = _set_pair_child_tab_fraction(
                    tab,
                    pair,
                    pair.one == new_gid,
                    new_win,
                    pair_span=pair_span,
                    target_frac=target_frac,
                    is_horizontal=axis_horizontal,
                )
                if relayout_paused:
                    n_wid = getattr(new_win, 'id', None)
                    if n_wid is not None:
                        _STORE.tab_bias_state.pop(int(n_wid), None)
                else:
                    _record_tab_bias_state(tab, new_win, axis_horizontal, pair_span=pair_span, applied_cells=applied)
            elif not relayout_paused:
                _record_tab_bias_state(
                    tab,
                    new_win,
                    axis_horizontal,
                    pair_span=1.0,
                    applied_cells=_window_cells(new_win, axis_horizontal),
                )
        finally:
            _IN_TAB_BIAS_SYNC = False
        return True

    layout = getattr(tab, 'current_layout', None)
    if layout is None or getattr(layout, 'name', '') != 'splits':
        return False
    pairs_root = getattr(layout, 'pairs_root', None)
    if pairs_root is None or not hasattr(pairs_root, 'pair_for_window'):
        return False

    orig_gid = _window_group_id(tab, orig_win)
    new_gid = _window_group_id(tab, new_win)
    if orig_gid is None or new_gid is None:
        return False

    inner = pairs_root.pair_for_window(new_gid)
    if inner is None:
        return False

    if bool(getattr(inner, 'horizontal', False)) == axis_horizontal:
        if after and inner.one == new_gid and inner.two == orig_gid:
            inner.one, inner.two = orig_gid, new_gid
        elif not after and inner.two == new_gid and inner.one == orig_gid:
            inner.one, inner.two = new_gid, orig_gid

    parent = inner.parent(pairs_root) if hasattr(inner, 'parent') else None
    target_pair = inner
    child_is_one = (inner.one == new_gid)

    if (
        parent is not None
        and bool(getattr(parent, 'horizontal', False)) == axis_horizontal
        and bool(getattr(inner, 'horizontal', False)) == axis_horizontal
    ):
        pair_cls = type(pairs_root)
        if after and parent.one is inner and parent.two is not None:
            rest = parent.two
            sub = pair_cls(horizontal=axis_horizontal)
            sub.one = new_gid
            sub.two = rest
            parent.one = orig_gid
            parent.two = sub
            target_pair = sub
            child_is_one = True
        elif not after and parent.two is inner and parent.one is not None:
            rest = parent.one
            sub = pair_cls(horizontal=axis_horizontal)
            sub.one = rest
            sub.two = new_gid
            parent.one = sub
            parent.two = orig_gid
            target_pair = sub
            child_is_one = False

    pair_span = _pair_axis_span(pairs_root, target_pair, axis_horizontal)
    _IN_TAB_BIAS_SYNC = True
    try:
        _, applied = _set_pair_child_tab_fraction(
            tab,
            target_pair,
            child_is_one,
            new_win,
            pair_span=pair_span,
            target_frac=target_frac,
            is_horizontal=axis_horizontal,
        )
    finally:
        _IN_TAB_BIAS_SYNC = False

    if relayout_paused:
        n_wid = getattr(new_win, 'id', None)
        if n_wid is not None:
            _STORE.tab_bias_state.pop(int(n_wid), None)
    else:
        _record_tab_bias_state(tab, new_win, axis_horizontal, pair_span=pair_span, applied_cells=applied)
    return True


def sync_tab_bias_windows(tab: Any, *, force: bool = False, cause: str = '') -> bool:
    """Maintain full-tab percentage sizing for panes tagged with `kmux_tab_bias_h` / `_w`."""
    global _IN_TAB_BIAS_SYNC
    if _IN_TAB_BIAS_SYNC or tab is None:
        return False
    tab_id = getattr(tab, 'id', None)
    if tab_id is not None:
        old_tid = _STORE.tab_bias_timers.pop(int(tab_id), None)
        if old_tid is not None:
            with suppress(Exception):
                from kitty.fast_data_types import remove_timer
                remove_timer(old_tid)
    layout = getattr(tab, 'current_layout', None)
    if layout is None or getattr(layout, 'name', '') != 'splits':
        return False
    pairs_root = getattr(layout, 'pairs_root', None)
    if pairs_root is None or not hasattr(pairs_root, 'pair_for_window'):
        return False

    live_wins = [w for w in (getattr(tab, 'windows', ()) or ()) if not getattr(w, 'destroyed', False)]
    if len(live_wins) < 2:
        return False

    any_changed = False
    for win in live_wins:
        spec = _parse_tab_bias_spec(win)
        if spec is None:
            continue
        is_horizontal, target_frac = spec
        wg_id = _window_group_id(tab, win)
        if wg_id is None:
            continue
        pair = pairs_root.pair_for_window(wg_id)
        if pair is None or bool(getattr(pair, 'horizontal', False)) != is_horizontal:
            continue
        if pair.one is None or pair.two is None:
            continue
        child_is_one = (pair.one == wg_id)
        other_child = pair.two if child_is_one else pair.one
        # Never fight an auto-sized drawer when it is the sole sibling in this pair.
        if isinstance(other_child, int) and _group_has_auto_sized_aux(tab, other_child):
            continue

        pair_span = _pair_axis_span(pairs_root, pair, is_horizontal)
        total_cells = _tab_total_cells(tab, is_horizontal)
        cur_cells = _window_cells(win, is_horizontal)
        wid = int(win.id)
        st = _STORE.tab_bias_state.get(wid)

        if st is not None:
            last_total = int(st.get('last_total_cells', 0))
            tab_changed = total_cells > 0 and last_total > 0 and abs(total_cells - last_total) >= 2
            win_count_changed = int(st.get('last_win_count', len(live_wins))) != len(live_wins)
            span_changed = abs(pair_span - float(st.get('last_pair_span', pair_span))) >= 0.005
            last_applied = int(st.get('last_applied_cells', 0))
            if (
                not force
                and cause != 'sibling_auto_resize'
                and not tab_changed
                and not win_count_changed
                and not span_changed
                and cur_cells > 0
                and last_applied > 0
                and cur_cells != last_applied
            ):
                st['manual_override'] = True
                st['last_applied_cells'] = cur_cells
                st['last_total_cells'] = total_cells
                st['last_win_count'] = len(live_wins)
                st['last_pair_span'] = pair_span
                continue
            if st.get('manual_override') and not force and not tab_changed and not win_count_changed:
                continue
            if (
                not force
                and not tab_changed
                and not win_count_changed
                and not span_changed
                and cur_cells > 0
                and cur_cells == last_applied
            ):
                continue

        _IN_TAB_BIAS_SYNC = True
        try:
            changed, after_cells = _set_pair_child_tab_fraction(
                tab,
                pair,
                child_is_one,
                win,
                pair_span=pair_span,
                target_frac=target_frac,
                is_horizontal=is_horizontal,
            )
        finally:
            _IN_TAB_BIAS_SYNC = False

        _record_tab_bias_state(
            tab,
            win,
            is_horizontal,
            pair_span=pair_span,
            applied_cells=after_cells,
            manual_override=False,
        )
        if changed:
            any_changed = True
    return any_changed


def _tab_has_tab_bias_windows(tab: Any, *, exclude_wid: int | None = None) -> bool:
    if tab is None:
        return False
    for w in getattr(tab, 'windows', ()) or ():
        if exclude_wid is not None and getattr(w, 'id', None) == exclude_wid:
            continue
        if _parse_tab_bias_spec(w) is not None:
            return True
    return False


def schedule_tab_bias_sync(boss: Any, tab: Any, *, delay: float = _TAB_BIAS_RESIZE_DEBOUNCE_SECS) -> None:
    if boss is None or tab is None:
        return
    tab_id = getattr(tab, 'id', None)
    if tab_id is None:
        return
    try:
        from kitty.fast_data_types import add_timer, remove_timer
    except ImportError:
        return
    itid = int(tab_id)
    old_tid = _STORE.tab_bias_timers.pop(itid, None)
    if old_tid is not None:
        with suppress(Exception):
            remove_timer(old_tid)

    def _fire(_tid: int) -> None:
        _STORE.tab_bias_timers.pop(itid, None)
        for tm in getattr(boss, 'all_tab_managers', ()) or ():
            for t in getattr(tm, 'tabs', ()) or ():
                if getattr(t, 'id', None) == itid:
                    sync_tab_bias_windows(t)
                    return

    _STORE.tab_bias_timers[itid] = add_timer(_fire, delay, False)


def on_window_resized(boss: Any, window: Any) -> None:
    if _IN_TAB_BIAS_SYNC or window is None:
        return
    tabref = getattr(window, 'tabref', None)
    tab = tabref() if callable(tabref) else None
    if tab is not None and _tab_has_tab_bias_windows(tab):
        schedule_tab_bias_sync(boss, tab, delay=_TAB_BIAS_RESIZE_DEBOUNCE_SECS)


def _tab_current_layout_name(tab: Any) -> str:
    if tab is None:
        return ''
    cur_name = str(getattr(tab, '_current_layout_name', '') or '').strip()
    if cur_name:
        return cur_name
    cur_layout = getattr(tab, 'current_layout', None)
    return str(getattr(cur_layout, 'name', '') or '').strip()


def _is_stack_layout_name(name: str) -> bool:
    s = (name or '').strip().lower()
    return s == 'stack' or s.startswith('stack:')


def _ensure_stack_layout_enabled(tab: Any) -> bool:
    """Ensure `'stack'` is present in `tab.enabled_layouts`; return True if appended."""
    enabled = getattr(tab, 'enabled_layouts', None)
    if not isinstance(enabled, list):
        return False
    for item in enabled:
        if isinstance(item, str) and _is_stack_layout_name(item):
            return False
    enabled.append('stack')
    return True


def _find_tab_by_id(boss: Any, tab_id: int | None) -> Any:
    if boss is None or tab_id is None:
        return None
    itid = int(tab_id)
    for tm in getattr(boss, 'all_tab_managers', ()) or ():
        for t in getattr(tm, 'tabs', ()) or ():
            if getattr(t, 'id', None) == itid:
                return t
    return None


def get_in_tab_overlay_tab_state(tab_id: int | None) -> dict[str, Any] | None:
    """Return a copy of the active whole-tab (`--in-tab`) overlay state for `tab_id`, or None."""
    if tab_id is None:
        return None
    with _LOCK:
        st = _STORE.in_tab_tab_state.get(int(tab_id))
        if st is None or not st.get('overlay_wids'):
            return None
        return {
            'tab_id': int(tab_id),
            'prev_layout_name': str(st.get('prev_layout_name') or ''),
            'prev_active_wid': st.get('prev_active_wid'),
            'switched_to_stack': bool(st.get('switched_to_stack')),
            'overlay_wids': list(st.get('overlay_wids') or ()),
        }


def _prepare_in_tab_overlay(
    tab: Any,
    prev_tab_active_win: Any,
    *,
    allow_stack_switch: bool = True,
) -> dict[str, Any]:
    """Snapshot tab layout/focus and switch `tab` to `stack` before launching an `--in-tab` overlay."""
    tab_id = getattr(tab, 'id', None)
    prev_layout = _tab_current_layout_name(tab)
    prev_last_used = str(getattr(tab, '_last_used_layout', '') or '').strip()
    prev_active_wid = getattr(prev_tab_active_win, 'id', None)
    added_stack = False
    switched_to_stack = False
    if allow_stack_switch and not _is_stack_layout_name(prev_layout):
        added_stack = _ensure_stack_layout_enabled(tab)
        goto_fn = getattr(tab, 'goto_layout', None)
        if callable(goto_fn):
            with suppress(Exception):
                goto_fn('stack')
                if _is_stack_layout_name(_tab_current_layout_name(tab)):
                    switched_to_stack = True
        if not switched_to_stack and added_stack:
            enabled = getattr(tab, 'enabled_layouts', None)
            if isinstance(enabled, list) and 'stack' in enabled:
                with suppress(ValueError):
                    enabled.remove('stack')
            added_stack = False
    return {
        'tab_id': int(tab_id) if tab_id is not None else None,
        'prev_layout_name': prev_layout,
        'prev_last_used_layout': prev_last_used,
        'prev_active_wid': int(prev_active_wid) if prev_active_wid is not None else None,
        'added_stack_layout': added_stack,
        'switched_to_stack': switched_to_stack,
    }


def _rollback_in_tab_overlay(tab: Any, prep: dict[str, Any] | None) -> None:
    """Undo a pre-launch `stack` switch if launching an `--in-tab` overlay fails."""
    if tab is None or not prep:
        return
    if prep.get('switched_to_stack'):
        prev_layout = str(prep.get('prev_layout_name') or '').strip()
        if prev_layout and _is_stack_layout_name(_tab_current_layout_name(tab)):
            with suppress(Exception):
                tab.goto_layout(prev_layout)
            prev_lul = str(prep.get('prev_last_used_layout') or '').strip()
            if prev_lul and prev_lul != prev_layout and hasattr(tab, '_last_used_layout'):
                with suppress(Exception):
                    tab._last_used_layout = prev_lul
    if prep.get('added_stack_layout'):
        enabled = getattr(tab, 'enabled_layouts', None)
        if isinstance(enabled, list) and 'stack' in enabled:
            with suppress(ValueError):
                enabled.remove('stack')


def register_in_tab_overlay(
    boss: Any,
    tab: Any,
    orig_win: Any,
    new_win: Any,
    prep: dict[str, Any],
) -> None:
    """Track an active whole-tab (`--in-tab`) overlay window and hook post-removal restoration."""
    n_wid = getattr(new_win, 'id', None)
    tab_id = prep.get('tab_id')
    if tab_id is None:
        tab_id = getattr(tab, 'id', None)
    if n_wid is None or tab_id is None:
        return
    in_wid = int(n_wid)
    itid = int(tab_id)
    orig_wid = getattr(orig_win, 'id', None)

    has_removal_hook = False
    removal_list = getattr(new_win, 'actions_on_removal', None)
    if isinstance(removal_list, list):
        if not any(getattr(cb, '_kmux_in_tab_removal_hook', False) for cb in removal_list):
            def _on_removal(_w: Any, _b: Any = boss, _wid: int = in_wid) -> None:
                mod = sys.modules.get('kitty_mux.ctl_server')
                fn = getattr(mod, 'release_in_tab_overlay', None) if mod is not None else None
                if callable(fn):
                    fn(_b, _wid, restore_layout=True, restore_focus=True)
                else:
                    release_in_tab_overlay(_b, _wid, restore_layout=True, restore_focus=True)

            setattr(_on_removal, '_kmux_in_tab_removal_hook', True)
            removal_list.append(_on_removal)
        has_removal_hook = True

    with _LOCK:
        _STORE.in_tab_overlays[in_wid] = {
            'window_id': in_wid,
            'tab_id': itid,
            'orig_wid': int(orig_wid) if orig_wid is not None else None,
            'prev_active_wid': prep.get('prev_active_wid'),
            'has_removal_hook': has_removal_hook,
            'was_active_on_close': None,
        }
        tst = _STORE.in_tab_tab_state.get(itid)
        if tst is None:
            _STORE.in_tab_tab_state[itid] = {
                'tab_id': itid,
                'prev_layout_name': str(prep.get('prev_layout_name') or ''),
                'prev_last_used_layout': str(prep.get('prev_last_used_layout') or ''),
                'prev_active_wid': prep.get('prev_active_wid'),
                'added_stack_layout': bool(prep.get('added_stack_layout')),
                'switched_to_stack': bool(prep.get('switched_to_stack')),
                'overlay_wids': [in_wid],
            }
        else:
            wids = tst.setdefault('overlay_wids', [])
            if in_wid not in wids:
                wids.append(in_wid)
            if prep.get('added_stack_layout'):
                tst['added_stack_layout'] = True
            if prep.get('switched_to_stack') and not tst.get('switched_to_stack'):
                tst['switched_to_stack'] = True
                if not tst.get('prev_layout_name'):
                    tst['prev_layout_name'] = str(prep.get('prev_layout_name') or '')


def release_in_tab_overlay(
    boss: Any,
    window_id: int | None,
    *,
    restore_layout: bool = True,
    restore_focus: bool = True,
) -> bool:
    """Release an `--in-tab` overlay and restore the originating tab's layout & focus when last one closes."""
    if window_id is None:
        return False
    in_wid = int(window_id)
    tab_state_to_restore: dict[str, Any] | None = None
    next_overlay_wid: int | None = None
    with _LOCK:
        entry = _STORE.in_tab_overlays.pop(in_wid, None)
        if entry is None:
            return False
        itid = int(entry['tab_id'])
        tst = _STORE.in_tab_tab_state.get(itid)
        if tst is not None:
            wids = tst.get('overlay_wids') or []
            if in_wid in wids:
                wids.remove(in_wid)
            if not wids:
                tab_state_to_restore = _STORE.in_tab_tab_state.pop(itid, None)
            else:
                next_overlay_wid = int(wids[-1])

    tab = _find_tab_by_id(boss, entry['tab_id'])
    if tab is None:
        return True

    live_wins = [
        w for w in (getattr(tab, 'windows', ()) or ())
        if not getattr(w, 'destroyed', False) and getattr(w, 'id', None) != in_wid
    ]
    if not live_wins:
        return True

    was_active = entry.get('was_active_on_close')
    orig_wid = entry.get('orig_wid')
    cur_active = getattr(tab, 'active_window', None)
    cur_active_wid = getattr(cur_active, 'id', None)

    if tab_state_to_restore is None:
        if restore_focus and next_overlay_wid is not None and (was_active is not False):
            target_next = next((w for w in live_wins if getattr(w, 'id', None) == next_overlay_wid), None)
            if target_next is not None:
                with suppress(Exception):
                    tab.set_active_window(target_next)
        _mark_all_tab_bars_dirty(boss)
        return True

    if restore_layout and tab_state_to_restore.get('switched_to_stack'):
        prev_layout = str(tab_state_to_restore.get('prev_layout_name') or '').strip()
        if prev_layout and _is_stack_layout_name(_tab_current_layout_name(tab)):
            with suppress(Exception):
                tab.goto_layout(prev_layout)
            prev_lul = str(tab_state_to_restore.get('prev_last_used_layout') or '').strip()
            if prev_lul and prev_lul != prev_layout and hasattr(tab, '_last_used_layout'):
                with suppress(Exception):
                    tab._last_used_layout = prev_lul

    if tab_state_to_restore.get('added_stack_layout'):
        enabled = getattr(tab, 'enabled_layouts', None)
        if isinstance(enabled, list) and 'stack' in enabled and not _is_stack_layout_name(_tab_current_layout_name(tab)):
            with suppress(ValueError):
                enabled.remove('stack')

    if restore_focus:
        should_restore_focus = (
            (was_active is True)
            or (was_active is None and cur_active_wid in (None, orig_wid, in_wid))
        )
        if should_restore_focus:
            prev_awid = tab_state_to_restore.get('prev_active_wid')
            if prev_awid is not None:
                target_win = next((w for w in live_wins if getattr(w, 'id', None) == int(prev_awid)), None)
                if target_win is not None:
                    with suppress(Exception):
                        tab.set_active_window(target_win)

    _mark_all_tab_bars_dirty(boss)
    return True


def reap_stale_in_tab_overlays(boss: Any) -> int:
    """Fallback cleanup for `--in-tab` overlays whose window vanished without firing `actions_on_removal`."""
    if boss is None:
        return 0
    wmap = getattr(boss, 'window_id_map', None) or {}
    stale_wids: list[int] = []
    with _LOCK:
        for wid in list(_STORE.in_tab_overlays.keys()):
            w = wmap.get(wid)
            if w is None or getattr(w, 'destroyed', False):
                stale_wids.append(wid)
    reaped = 0
    for wid in stale_wids:
        if release_in_tab_overlay(boss, wid, restore_layout=True, restore_focus=True):
            reaped += 1
    return reaped


def _is_closing_in_pane_overlay(tab: Any, window: Any) -> bool:
    """Return True if closing `window` shares its window group with another live window."""
    if tab is None or window is None:
        return False
    wlist = getattr(tab, 'windows', None)
    if wlist is None or not hasattr(wlist, 'windows_in_group_of'):
        return False
    wid = getattr(window, 'id', None)
    try:
        g_wins = list(wlist.windows_in_group_of(window) or ())
    except Exception:
        return False
    for other in g_wins:
        if other is None or other is window:
            continue
        if wid is not None and getattr(other, 'id', None) == wid:
            continue
        if not getattr(other, 'destroyed', False):
            return True
    return False


def _unzoom_target_layout_name(tab: Any) -> str:
    enabled = getattr(tab, 'enabled_layouts', None)
    if isinstance(enabled, list):
        for item in enabled:
            if isinstance(item, str) and item.strip().lower().split(':', 1)[0] == 'splits':
                return 'splits'
        prev_lul = str(getattr(tab, '_last_used_layout', '') or '').strip()
        if prev_lul and not _is_stack_layout_name(prev_lul):
            return prev_lul
        for item in enabled:
            if isinstance(item, str) and item.strip() and not _is_stack_layout_name(item):
                return item.strip()
    return 'splits'


def _unzoom_tab_on_pane_close(tab: Any, window: Any) -> bool:
    """Restore `splits` layout when a non-overlay pane closes in a zoomed (`stack`) tab.

    Unzooms when the closing pane was the active (zoomed) pane or when closing it leaves
    <=1 live pane in the tab. Preserves zoom when closing an in-pane overlay over a zoomed
    pane, when an `--in-tab` overlay owns the tab's stack state, or when a hidden sibling
    exits while >=2 panes remain.
    """
    if tab is None or window is None:
        return False
    if not _is_stack_layout_name(_tab_current_layout_name(tab)):
        return False
    tab_id = getattr(tab, 'id', None)
    if tab_id is not None and get_in_tab_overlay_tab_state(int(tab_id)) is not None:
        return False
    if _is_closing_in_pane_overlay(tab, window):
        return False
    wid = getattr(window, 'id', None)
    remaining_wins = [
        w for w in (getattr(tab, 'windows', ()) or ())
        if w is not None
        and w is not window
        and (wid is None or getattr(w, 'id', None) != wid)
        and not getattr(w, 'destroyed', False)
    ]
    if not remaining_wins:
        return False
    cur_active = getattr(tab, 'active_window', None)
    was_active = (
        cur_active is window
        or (wid is not None and cur_active is not None and getattr(cur_active, 'id', None) == wid)
    )
    if not was_active and len(remaining_wins) > 1:
        return False
    goto_fn = getattr(tab, 'goto_layout', None)
    if not callable(goto_fn):
        return False
    target_layout = _unzoom_target_layout_name(tab)
    prev_allow = getattr(tab, 'allow_relayouts', None)
    if isinstance(prev_allow, bool):
        tab.allow_relayouts = False
    try:
        with suppress(Exception):
            goto_fn(target_layout)
    finally:
        if isinstance(prev_allow, bool):
            tab.allow_relayouts = prev_allow
    return not _is_stack_layout_name(_tab_current_layout_name(tab))


def on_window_closed(boss: Any, window: Any) -> None:
    if window is None:
        return
    wid = getattr(window, 'id', None)
    if wid is not None:
        _STORE.tab_bias_state.pop(int(wid), None)
    uv = getattr(window, 'user_vars', None) or {}
    was_overlay_panel = str(uv.get('kmux_ephemeral_panel') or '').strip() == '1'
    if was_overlay_panel:
        _record_recent_panel_caller(window)
    tabref = getattr(window, 'tabref', None)
    tab = tabref() if callable(tabref) else None
    was_in_tab_overlay = False
    release_now = False
    if wid is not None:
        iwid = int(wid)
        with _LOCK:
            entry = _STORE.in_tab_overlays.get(iwid)
            if entry is not None:
                was_in_tab_overlay = True
                cur_tab = tab if tab is not None else _find_tab_by_id(boss, entry.get('tab_id'))
                cur_active = getattr(cur_tab, 'active_window', None) if cur_tab is not None else None
                entry['was_active_on_close'] = (
                    cur_active is window
                    or (cur_active is not None and getattr(cur_active, 'id', None) == iwid)
                )
                release_now = not bool(entry.get('has_removal_hook'))
    if release_now and wid is not None:
        release_in_tab_overlay(boss, int(wid), restore_layout=True, restore_focus=True)
    unzoomed_on_close = False
    if tab is not None and not was_in_tab_overlay and not was_overlay_panel:
        unzoomed_on_close = _unzoom_tab_on_pane_close(tab, window)
    if tab is not None and _tab_has_tab_bias_windows(tab, exclude_wid=wid):
        schedule_tab_bias_sync(boss, tab, delay=_TAB_BIAS_CLOSE_DEBOUNCE_SECS)
    if (
        was_overlay_panel
        or was_in_tab_overlay
        or unzoomed_on_close
        or (tab is not None and (_is_closing_in_pane_overlay(tab, window) or registry.in_pane_overlay_parent(tab, window) is not None))
    ):
        _mark_all_tab_bars_dirty(boss)


def _is_managed_window_for_pin(win: Any) -> bool:
    uv = getattr(win, 'user_vars', None) or {}
    if uv.get('shpool_session'):
        return True
    ident = registry.resolve_pane_identity(win, register=False)
    return bool(ident and ident.get('session'))


def _is_tab_pinned(tab_obj: Any) -> bool:
    """Return True iff `tab_obj` renders as a pinned tab (matches `tab_model.summarize_tab`)."""
    if tab_obj is None:
        return False
    live_ws = [
        w for w in (getattr(tab_obj, 'windows', ()) or ())
        if not getattr(w, 'destroyed', False)
    ]
    if not live_ws:
        return False
    primary_win = tab_model.select_primary_window(
        live_ws,
        getattr(tab_obj, 'active_window', None),
        is_aux_fn=registry.is_aux_window,
        is_managed_fn=_is_managed_window_for_pin,
    )
    if primary_win is not None:
        if str((getattr(primary_win, 'user_vars', None) or {}).get('pin_icon') or '').strip():
            return True
    exp_name = str(getattr(tab_obj, 'name', '') or '').strip()
    if exp_name:
        return False
    for w in live_ws:
        if str((getattr(w, 'user_vars', None) or {}).get('pin_icon') or '').strip():
            return True
    return False


def _tab_session_key_for_placement(tab_obj: Any, ws_set: set[str]) -> str:
    raw = (
        shpool_state.tab_session_name(tab_obj)
        or str(getattr(tab_obj, 'created_in_session_name', '') or '')
    ).strip()
    if not raw or raw == registry.LOCAL_SESSION_KEY:
        return registry.LOCAL_SESSION_KEY
    if ws_set and raw not in ws_set:
        return registry.LOCAL_SESSION_KEY
    return raw


def _compute_new_tab_insert_index(
    tm: Any,
    caller_tab: Any,
    new_tab: Any,
    location: str,
    *,
    os_wid: int | None = None,
    tab_session: str = '',
) -> int | None:
    """Compute target index in `tm.tabs` for `new_tab` under `location` (`after`/`before`/`first`).

    Operates strictly within the caller's session so interleaved tabs from other
    sessions in the same OS window are unaffected. When `location` is `after` or
    `before` and `caller_tab` is pinned, steps past the contiguous pinned tab
    group in the same session so pinned tabs are never split.
    """
    loc = (location or '').strip().lower()
    if loc == 'neighbor':
        loc = 'after'
    if loc not in ('after', 'before', 'first'):
        return None
    tabs = getattr(tm, 'tabs', None)
    if not isinstance(tabs, list) or new_tab not in tabs:
        return None
    other_tabs = [t for t in tabs if t is not new_tab]
    if not other_tabs:
        return None

    ws_set: set[str] = set()
    if os_wid is not None:
        for meta in registry.get_workspaces_in_os_window(int(os_wid)):
            sn = (meta.get('session_name') or '').strip()
            if sn:
                ws_set.add(sn)
    raw_caller_sn = (tab_session or '').strip()
    if raw_caller_sn:
        caller_key = (
            registry.LOCAL_SESSION_KEY
            if (raw_caller_sn == registry.LOCAL_SESSION_KEY or (ws_set and raw_caller_sn not in ws_set))
            else raw_caller_sn
        )
    else:
        caller_key = _tab_session_key_for_placement(caller_tab, ws_set)

    same_sess_indices = [
        i for i, t in enumerate(other_tabs)
        if _tab_session_key_for_placement(t, ws_set) == caller_key
    ]
    if loc == 'first':
        return same_sess_indices[0] if same_sess_indices else 0

    try:
        caller_other_idx = other_tabs.index(caller_tab)
    except ValueError:
        return None
    if caller_other_idx not in same_sess_indices:
        same_sess_indices = sorted(set(same_sess_indices) | {caller_other_idx})
    s_pos = same_sess_indices.index(caller_other_idx)

    caller_pinned = _is_tab_pinned(caller_tab)
    if loc == 'after':
        anchor_s_pos = s_pos
        if caller_pinned:
            while (
                anchor_s_pos + 1 < len(same_sess_indices)
                and _is_tab_pinned(other_tabs[same_sess_indices[anchor_s_pos + 1]])
            ):
                anchor_s_pos += 1
        return same_sess_indices[anchor_s_pos] + 1

    # loc == 'before'
    anchor_s_pos = s_pos
    if caller_pinned:
        while (
            anchor_s_pos - 1 >= 0
            and _is_tab_pinned(other_tabs[same_sess_indices[anchor_s_pos - 1]])
        ):
            anchor_s_pos -= 1
    return same_sess_indices[anchor_s_pos]


def _move_tab_to_index(tm: Any, tab_obj: Any, desired_idx: int) -> bool:
    """Move `tab_obj` to `desired_idx` in `tm.tabs`, keeping Kitty C state and active_tab synced."""
    tabs = getattr(tm, 'tabs', None)
    if not isinstance(tabs, list):
        return False
    try:
        cur_idx = tabs.index(tab_obj)
    except ValueError:
        return False
    desired_idx = max(0, min(int(desired_idx), len(tabs) - 1))
    if cur_idx == desired_idx:
        return False
    active_before = getattr(tm, 'active_tab', None)
    swap_fn = getattr(tm, 'swap_tabs', None)
    if callable(swap_fn):
        step = 1 if cur_idx < desired_idx else -1
        for i in range(cur_idx, desired_idx, step):
            swap_fn(i, i + step)
    else:
        tabs.pop(cur_idx)
        tabs.insert(desired_idx, tab_obj)
    if active_before is not None:
        with suppress(ValueError):
            new_active_idx = tabs.index(active_before)
            set_idx_fn = getattr(tm, '_set_active_tab', None)
            if callable(set_idx_fn):
                with suppress(Exception):
                    set_idx_fn(new_active_idx, store_in_history=False)
            elif getattr(tm, 'active_tab', None) is not active_before:
                set_tab_fn = getattr(tm, 'set_active_tab', None)
                if callable(set_tab_fn):
                    with suppress(Exception):
                        set_tab_fn(active_before)
    return True


def _place_new_tab(
    tm: Any,
    caller_tab: Any,
    new_tab: Any,
    location: str,
    *,
    os_wid: int | None = None,
    tab_session: str = '',
) -> bool:
    desired_idx = _compute_new_tab_insert_index(
        tm,
        caller_tab,
        new_tab,
        location,
        os_wid=os_wid,
        tab_session=tab_session,
    )
    if desired_idx is None:
        return False
    return _move_tab_to_index(tm, new_tab, desired_idx)


def _op_launch(boss: Any, bound_host: str, op: str, req: dict[str, Any], wait_token: str = '') -> dict[str, Any]:
    validated, err = _validate_launch_request(op, req)
    if validated is None:
        return {'ok': False, 'error': err}

    caller_token = str(req.get('caller_token') or '').strip()
    caller_wid = _parse_caller_wid(req)
    caller_sess = str(req.get('caller_session') or req.get('session') or '').strip()
    caller_ws_id = str(req.get('caller_ws_id') or req.get('ws_id') or '').strip()
    target = validated['target']
    ctx = None
    if op in ('split', 'new_tab') and target:
        resolved = _resolve_target_window(boss, bound_host, target)
        if resolved is not None and (getattr(resolved[2], 'user_vars', None) or {}).get('kmux_ephemeral_panel') != '1':
            ctx = resolved
    if ctx is None:
        strict_overlay = (op == 'overlay')
        ctx = _find_caller_context(
            boss,
            bound_host,
            caller_token=caller_token,
            caller_wid=caller_wid,
            caller_session=caller_sess,
            caller_ws_id=caller_ws_id,
            allow_fallback=(not strict_overlay),
            allow_ws_id_fallback=(not strict_overlay),
            strict_match=strict_overlay,
            allow_overlay_caller_wid=bool(req.get('caller_wid_from_overlay')),
        )
    if ctx is None:
        if op == 'overlay':
            return {'ok': False, 'error': f'caller pane is not attached in Kitty for host {bound_host}'}
        return {'ok': False, 'error': f'no open Kitty window for host {bound_host}'}
    tm, tab, orig_win = ctx

    cwd = validated['cwd']
    title = validated['title']
    cmd_args = validated['cmd_args']
    env_map = validated['env_map']
    direction = validated['direction'] or 'down'
    edge = validated['edge']
    bias = validated['bias']
    tab_bias = validated['tab_bias']
    zoom = validated['zoom']
    dont_take_focus = validated['dont_take_focus']
    in_pane = validated['in_pane']
    in_tab = validated['in_tab']
    ephemeral = validated['ephemeral']
    location = validated['location']
    effective_zoom = (op == 'split') and zoom and (not dont_take_focus)

    os_wid = getattr(tm, 'os_window_id', None)
    ws_meta = shpool_state.get_workspace_for_window(orig_win)
    tab_session = shpool_state.tab_session_name(tab)
    prev_tab = getattr(tm, 'active_tab', None)
    prev_tab_active_win = getattr(tab, 'active_window', None)
    split_prev_layout = _tab_current_layout_name(tab) if effective_zoom else ''
    split_prev_allow_relayouts = getattr(tab, 'allow_relayouts', None) if effective_zoom else None
    split_relayout_paused = False
    new_win: Any = None

    launch_args: list[str] = []
    use_os_panel = False
    tab_bias_var_key = ''
    in_tab_prep: dict[str, Any] | None = None
    try:
        if op == 'overlay':
            ov_cols = validated.get('columns')
            ov_lines = validated.get('lines')
            ov_size_req: dict[str, Any] = {}
            if ov_cols is not None:
                ov_size_req['columns'] = ov_cols
            if ov_lines is not None:
                ov_size_req['lines'] = ov_lines
            if not in_pane and not in_tab and not dont_take_focus and _can_use_os_panel():
                use_os_panel = True
                launch_args.extend(_build_overlay_panel_launch_args(boss, orig_win, os_wid, ov_size_req))
            else:
                launch_args.append('--type=overlay')
                launch_args.append('--var=kmux_aux_pane=1')
                if in_tab:
                    launch_args.append('--var=kmux_in_tab_overlay=1')
                if getattr(orig_win, 'id', None) is not None:
                    launch_args.append(f'--next-to=id:{orig_win.id}')
                    if in_tab:
                        launch_args.append(f'--var=kmux_caller_wid={int(orig_win.id)}')
            if ov_cols is not None:
                launch_args.append(f'--var=kmux_overlay_cols={ov_cols}')
            if ov_lines is not None:
                launch_args.append(f'--var=kmux_overlay_lines={ov_lines}')
        elif op == 'new_tab':
            launch_args.append('--type=tab')
            if getattr(orig_win, 'id', None) is not None:
                launch_args.append(f'--next-to=id:{orig_win.id}')
        else:
            axis = 'vsplit' if direction in ('left', 'right', 'vsplit') else 'hsplit'
            launch_args.append(f'--location={axis}')
            if getattr(orig_win, 'id', None) is not None:
                launch_args.append(f'--next-to=id:{orig_win.id}')
            if bias is not None and not tab_bias:
                launch_args.append(f'--bias={bias:g}')
            if tab_bias and bias is not None:
                tab_bias_var_key = 'kmux_tab_bias_w' if axis == 'vsplit' else 'kmux_tab_bias_h'
                launch_args.append(f'--var={tab_bias_var_key}={bias:g}')
            if effective_zoom and isinstance(split_prev_allow_relayouts, bool):
                tab.allow_relayouts = False
                split_relayout_paused = True
            with suppress(Exception):
                tab.goto_layout('splits')

        if tab_session and op in ('new_tab', 'split'):
            launch_args.append(f'--add-to-session={tab_session}')
        if title:
            launch_args.append(f'--title={title}')
            if op == 'new_tab':
                launch_args.append(f'--tab-title={title}')
                launch_args.append(f'--var=tab_name={title}')
        if dont_take_focus:
            launch_args.append('--keep-focus')
        launch_args.append(f'--var=kmux_ctl_host={bound_host}')
        if wait_token:
            launch_args.append(f'--var=kmux_wait_token={wait_token}')

        new_sess_name = ''
        pane_token = ''
        managed_exec_cmd = ''
        if not ephemeral and ws_meta and os_wid is not None:
            ws_sname = ws_meta.get('session_name') or shpool_state.make_kitty_session_name(
                ws_meta['host'], ws_meta['ws_id']
            )
            seq = shpool_state.allocate_next_pane_seq(os_wid, session_name=ws_sname)
            new_sess_name = shpool_mux.make_pty_name(ws_meta['ws_id'], seq)
            managed_env = dict(env_map)
            if use_os_panel and getattr(orig_win, 'id', None) is not None:
                managed_env.setdefault('KMUX_CALLER_WID', str(orig_win.id))
            if cmd_args or managed_env:
                managed_exec_cmd = _build_managed_exec_cmd(cmd_args, managed_env)
            launch_args = manifest.build_managed_pane_launch_args(
                ws_meta['host'],
                new_sess_name,
                cwd=cwd,
                ws_id=ws_meta['ws_id'],
                ws_name=ws_meta.get('ws_name') or ws_meta['ws_id'],
                client_id=ws_meta.get('client_id') or '',
                aux=(op == 'overlay'),
                title=title,
                exec_cmd=managed_exec_cmd,
                extra_opts=launch_args,
            )
        else:
            pane_token = uuid.uuid4().hex[:16]
            if ws_meta and op in ('new_tab', 'split'):
                launch_args.extend([
                    f'--var=shpool_host={ws_meta["host"]}',
                    f'--var=shpool_ws_id={ws_meta["ws_id"]}',
                    f'--var=shpool_ws_name={ws_meta.get("ws_name") or ws_meta["ws_id"]}',
                ])
                if cwd:
                    launch_args.append(f'--var=remote_cwd={cwd}')
            exec_env = dict(env_map)
            if use_os_panel and getattr(orig_win, 'id', None) is not None:
                exec_env.setdefault('KMUX_CALLER_WID', str(orig_win.id))
            launch_args.extend(
                _build_remote_exec_cmd(bound_host, cwd, cmd_args, exec_env, pane_token=pane_token)
            )

        child_death_cb: Any = None
        if wait_token:
            def _on_child_death(
                exit_status: Any,
                exc: BaseException | None = None,
                _tok: str = wait_token,
            ) -> None:
                code = _waitstatus_to_exitcode(exit_status, exc)
                with _LOCK:
                    w_rec = _STORE.waiters.get(_tok)
                if w_rec is not None:
                    _complete_waiter(w_rec, code)

            child_death_cb = _on_child_death

        if op == 'overlay' and in_tab:
            in_tab_prep = _prepare_in_tab_overlay(
                tab,
                prev_tab_active_win,
                allow_stack_switch=(not dont_take_focus or prev_tab is not tab),
            )

        try:
            new_win = _invoke_kitty_launch(
                boss,
                launch_args,
                op=op,
                target_tab=tab,
                orig_win=orig_win,
                use_os_panel=use_os_panel,
                child_death_callback=child_death_cb,
            )
        except Exception:
            if in_tab_prep is not None:
                _rollback_in_tab_overlay(tab, in_tab_prep)
            raise

        if new_win is None and in_tab_prep is not None:
            _rollback_in_tab_overlay(tab, in_tab_prep)
        elif new_win is not None and in_tab_prep is not None:
            register_in_tab_overlay(boss, tab, orig_win, new_win, in_tab_prep)

        if wait_token:
            pid_monitored = bool(getattr(child_death_cb, '_kmux_pid_monitored', False))
            failed_waiter: _Waiter | None = None
            with _LOCK:
                waiter = _STORE.waiters.get(wait_token)
                if waiter is not None:
                    if pid_monitored:
                        waiter.has_pid_monitor = True
                    if new_win is not None and getattr(new_win, 'id', None) is not None:
                        waiter.window_id = int(new_win.id)
                    elif not waiter.done:
                        failed_waiter = waiter
            if failed_waiter is not None:
                _complete_waiter(failed_waiter, -1)

        if new_win is not None:
            n_wid = getattr(new_win, 'id', None)
            if n_wid is not None:
                registry.register_pane(
                    n_wid,
                    host=(ws_meta['host'] if ws_meta else bound_host),
                    session=new_sess_name,
                    ws_id=(ws_meta['ws_id'] if (ws_meta and (op in ('new_tab', 'split') or not ephemeral)) else ''),
                    ws_name=((ws_meta.get('ws_name') or ws_meta['ws_id']) if (ws_meta and (op in ('new_tab', 'split') or not ephemeral)) else ''),
                    is_placeholder=False,
                    ctl_host=bound_host,
                    wait_token=wait_token,
                    pane_token=pane_token,
                    aux=(op == 'overlay'),
                    exec_cmd=managed_exec_cmd,
                    pane_title=title,
                )
            if tab_session and not use_os_panel:
                with suppress(Exception):
                    new_win.created_in_session_name = tab_session
                if op == 'new_tab':
                    with suppress(Exception):
                        tref = getattr(new_win, 'tabref', None)
                        new_tab_s = tref() if callable(tref) else None
                        if new_tab_s is not None:
                            new_tab_s.created_in_session_name = tab_session
            if use_os_panel:
                with suppress(Exception):
                    panel_tm = None
                    n_os_wid = getattr(new_win, 'os_window_id', None)
                    if n_os_wid is not None:
                        panel_tm = (getattr(boss, 'os_window_map', None) or {}).get(n_os_wid)
                    if panel_tm is None:
                        tref = getattr(new_win, 'tabref', None)
                        ptab = tref() if callable(tref) else None
                        tmref = getattr(ptab, 'tab_manager_ref', None) if ptab is not None else None
                        panel_tm = tmref() if callable(tmref) else None
                    if panel_tm is not None:
                        telemetry.apply_tab_bar_visibility_for_tm(panel_tm, False)
                        panel_tm.mark_tab_bar_dirty()
                with suppress(Exception):
                    telemetry.sync_all_tab_bars(boss)
                _mark_all_tab_bars_dirty(boss, fallback_tm=tm)
            if op == 'new_tab' and title:
                with suppress(Exception):
                    tref = getattr(new_win, 'tabref', None)
                    new_tab = tref() if callable(tref) else getattr(tm, 'active_tab', None)
                    if new_tab is not None and new_tab is not tab:
                        new_tab.set_title(title)
            if op == 'new_tab' and location and location != 'last':
                with suppress(Exception):
                    tref = getattr(new_win, 'tabref', None)
                    new_tab_p = tref() if callable(tref) else None
                    if new_tab_p is not None and new_tab_p is not tab:
                        _place_new_tab(
                            tm,
                            tab,
                            new_tab_p,
                            location,
                            os_wid=os_wid,
                            tab_session=tab_session,
                        )

        if op == 'split' and new_win is not None:
            if tab_bias_var_key and bias is not None:
                uv_new = getattr(new_win, 'user_vars', None)
                if isinstance(uv_new, dict):
                    uv_new.setdefault(tab_bias_var_key, f'{bias:g}')
            if tab_bias and bias is not None:
                _apply_tab_bias_split(
                    tab,
                    orig_win,
                    new_win,
                    direction=direction,
                    bias=bias,
                    edge=edge,
                )
                if not dont_take_focus:
                    with suppress(Exception):
                        tab.set_active_window(new_win)
            elif edge in ('top', 'bottom', 'left', 'right') or direction in ('left', 'up'):
                with suppress(Exception):
                    tab.set_active_window(new_win)
                if edge in ('top', 'bottom', 'left', 'right'):
                    with suppress(Exception):
                        tab.layout_action('move_to_screen_edge', (edge,))
                    if bias is not None:
                        with suppress(Exception):
                            tab.layout_action('bias', (f'{bias:g}',))
                elif direction in ('left', 'up'):
                    with suppress(Exception):
                        tab.layout_action('rotate', ('180',))
            if effective_zoom:
                with suppress(Exception):
                    tab.set_active_window(new_win)
                _ensure_stack_layout_enabled(tab)
                if split_relayout_paused:
                    tab.allow_relayouts = split_prev_allow_relayouts
                    split_relayout_paused = False
                with suppress(Exception):
                    tab.goto_layout('stack')
                if not _is_stack_layout_name(_tab_current_layout_name(tab)):
                    with suppress(Exception):
                        tab.relayout()
            if dont_take_focus:
                restore_win = prev_tab_active_win if (
                    prev_tab_active_win is not None and not getattr(prev_tab_active_win, 'destroyed', False)
                ) else orig_win
                with suppress(Exception):
                    tab.set_active_window(restore_win)
        elif op == 'overlay' and dont_take_focus and prev_tab_active_win is not None and not (in_tab and prev_tab is not tab):
            if not getattr(prev_tab_active_win, 'destroyed', False):
                with suppress(Exception):
                    tab.set_active_window(prev_tab_active_win)
    finally:
        if split_relayout_paused:
            tab.allow_relayouts = split_prev_allow_relayouts
            split_relayout_paused = False
            if new_win is None and split_prev_layout and _tab_current_layout_name(tab) != split_prev_layout:
                with suppress(Exception):
                    tab.goto_layout(split_prev_layout)
            else:
                with suppress(Exception):
                    tab.relayout()

    if dont_take_focus:
        if prev_tab is not None and getattr(tm, 'active_tab', None) is not prev_tab:
            with suppress(Exception):
                tm.set_active_tab(prev_tab)
    elif op in ('split', 'overlay'):
        # Focus-taking split/overlay from a background tab activates that tab (D-4)
        if getattr(tm, 'active_tab', None) is not tab:
            with suppress(Exception):
                tm.set_active_tab(tab)
        if op == 'overlay' and not use_os_panel and new_win is not None:
            with suppress(Exception):
                tab.set_active_window(new_win)
        if os_wid is not None and (op == 'split' or (op == 'overlay' and not use_os_panel)):
            with suppress(Exception):
                from kitty.fast_data_types import focus_os_window
                focus_os_window(os_wid)
    elif op == 'new_tab' and new_win is not None:
        with suppress(Exception):
            tref = getattr(new_win, 'tabref', None)
            new_tab_f = tref() if callable(tref) else None
            if new_tab_f is not None and getattr(tm, 'active_tab', None) is not new_tab_f:
                tm.set_active_tab(new_tab_f)
        if os_wid is not None:
            with suppress(Exception):
                from kitty.fast_data_types import focus_os_window
                focus_os_window(os_wid)

    if not ephemeral and ws_meta and os_wid is not None and new_win is not None and op in ('new_tab', 'split'):
        save_sname = (
            ws_meta.get('session_name')
            or shpool_state.make_kitty_session_name(ws_meta['host'], ws_meta['ws_id'])
        )
        with suppress(Exception):
            ws_sync.schedule_save(boss, os_wid, session_name=save_sname)
        # Immediately persist on a background thread so server-side `kmux-ctl ls` sees
        # the newly created pane within ~100ms (without waiting for the 1.5s debounce).
        threading.Thread(
            target=_flush_workspace_save_from_bg,
            args=(boss, int(os_wid), save_sname),
            name=f'kitty-mux-ctl-save-{new_sess_name or os_wid}',
            daemon=True,
        ).start()

    with suppress(Exception):
        shpool_state.sync_tab_bar_filter(boss)
    with suppress(Exception):
        tm.mark_tab_bar_dirty()

    return {
        'ok': True,
        'window_id': getattr(new_win, 'id', None),
        'session': new_sess_name,
        'wait_token': wait_token,
    }


def _window_cwd_hint(w: Any) -> str:
    uv = getattr(w, 'user_vars', None) or {}
    rcwd = str(uv.get('remote_cwd') or '').strip()
    if rcwd:
        return rcwd
    with suppress(Exception):
        c = getattr(w, 'cwd_of_child', None)
        val = c() if callable(c) else c
        if isinstance(val, str) and val.strip():
            return val.strip()
    ident = registry.resolve_pane_identity(w) or {}
    return str(ident.get('cwd') or '').strip()


def _window_fg_cmd_hint(w: Any) -> str:
    with suppress(Exception):
        child = getattr(w, 'child', None)
        if child is not None:
            fg = getattr(child, 'foreground_cmdline', None)
            val = fg() if callable(fg) else fg
            if isinstance(val, (list, tuple)) and val:
                cmd0 = str(val[0] or '').strip()
                if cmd0:
                    return os.path.basename(cmd0.lstrip('-'))
    return ''


def _snapshot_host_windows(boss: Any, target_host: str) -> list[dict[str, Any]]:
    """Snapshot live non-ephemeral Kitty windows belonging to `target_host` (main thread)."""
    out: list[dict[str, Any]] = []
    for tm in getattr(boss, 'all_tab_managers', ()) or ():
        os_wid = getattr(tm, 'os_window_id', None)
        active_tab = getattr(tm, 'active_tab', None)
        for tidx, t in enumerate(getattr(tm, 'tabs', ()) or ()):
            active_win = getattr(t, 'active_window', None)
            for w in getattr(t, 'windows', ()) or ():
                if getattr(w, 'destroyed', False):
                    continue
                uv = getattr(w, 'user_vars', None) or {}
                if uv.get('kmux_ephemeral_panel') == '1':
                    continue
                if registry.is_placeholder_window(w):
                    continue
                if not _host_matches(_window_host(w), target_host):
                    continue
                ident = registry.resolve_pane_identity(w) or {}
                ws_meta = registry.get_workspace_for_window(w) or {}
                sess = str(ident.get('session') or '').strip()
                tab_title = str(
                    uv.get('tab_name')
                    or getattr(t, 'title', '')
                    or getattr(w, 'title', '')
                    or ''
                ).strip()
                ps_rec = tab_model.extract_program_status_record(w)
                entry: dict[str, Any] = {
                    'window_id': int(getattr(w, 'id', 0) or 0),
                    'tab_id': int(getattr(t, 'id', 0) or 0),
                    'tab_idx': tidx,
                    'os_window_id': int(os_wid) if isinstance(os_wid, int) else None,
                    'session': sess,
                    'ws_id': str(ident.get('ws_id') or ws_meta.get('ws_id') or '').strip(),
                    'ws_name': str(ws_meta.get('ws_name') or ident.get('ws_name') or '').strip(),
                    'tab_title': tab_title,
                    'cwd': _window_cwd_hint(w),
                    'fg_cmd': _window_fg_cmd_hint(w),
                    'is_active_tab': (t is active_tab),
                    'is_active_pane': (w is active_win),
                }
                if ps_rec is not None:
                    entry['program_status'] = ps_rec
                out.append(entry)
    return out


def _snapshot_all_host_window_counts(boss: Any) -> dict[str, int]:
    """Count open non-ephemeral Kitty windows per normalized host (main thread)."""
    counts: dict[str, int] = {}
    for tm in getattr(boss, 'all_tab_managers', ()) or ():
        for t in getattr(tm, 'tabs', ()) or ():
            for w in getattr(t, 'windows', ()) or ():
                if getattr(w, 'destroyed', False):
                    continue
                if (getattr(w, 'user_vars', None) or {}).get('kmux_ephemeral_panel') == '1':
                    continue
                raw_h = _window_host(w)
                h = 'local' if (not raw_h or ssh_util.is_local_host(raw_h)) else raw_h
                counts[h] = counts.get(h, 0) + 1
    return counts


def _resolve_tunnel_target_host(
    bound_host: str,
    req: dict[str, Any],
    *,
    allow_all_for_local: bool = False,
) -> tuple[str, str]:
    """Resolve and scope the remote host for `tunnel_*` RPCs.

    Remote callers may only ever target their own `bound_host`. Local callers
    may target any validated remote host (or omit `--host` when listing/closing).
    """
    raw_target = str(req.get('target_host') or req.get('host') or '').strip()
    if bound_host != 'local':
        if not raw_target:
            return (bound_host, '')
        if ssh_util.is_local_host(raw_target):
            return ('', 'remote tunnel commands may only target the caller host')
        resolved = mux_config.resolve_host_alias(raw_target)
        if _host_matches(resolved, bound_host):
            return (bound_host, '')
        return ('', 'remote tunnel commands may only target the caller host')

    if not raw_target:
        if allow_all_for_local:
            return ('', '')
        return ('', 'missing --host (specify a remote host for the tunnel)')
    if ssh_util.is_local_host(raw_target):
        return ('', "cannot target 'local' for an SSH tunnel")
    resolved = mux_config.resolve_host_alias(raw_target)
    if ssh_util.is_local_host(resolved):
        return ('', "cannot target 'local' for an SSH tunnel")
    try:
        valid = ssh_util.validate_host(resolved)
    except ValueError as err:
        return ('', str(err))
    return (valid, '')


def _notify_tunnel_opened(boss: Any, tunnel: dict[str, Any]) -> None:
    if boss is None or not isinstance(tunnel, dict):
        return
    host = str(tunnel.get('host') or '')
    disp_host = mux_config.display_host_alias(host) or host
    direction = str(tunnel.get('direction') or mux_tunnels.DIR_TO_LOCAL)
    lport = int(tunnel.get('local_port') or 0)
    rport = int(tunnel.get('remote_port') or 0)
    ttl_str = mux_tunnels.format_duration_short(int(tunnel.get('ttl_secs') or 0))
    label = str(tunnel.get('label') or '').strip()
    if direction == mux_tunnels.DIR_TO_LOCAL:
        mapping = f'{disp_host} :{rport} \u2192 localhost:{lport}'
    else:
        mapping = f'localhost:{lport} \u2192 {disp_host} :{rport}'
    body = f'{mapping} ({ttl_str})' + (f' \u00b7 {label}' if label else '')
    mainthread.call_on_main(lambda: mux_plugins.notify(boss, 'SSH Tunnel Opened', body))


def _handle_tunnel_conn(
    boss: Any,
    srv: '_HostCtlServer',
    conn: socket.socket,
    op: str,
    req: dict[str, Any],
    conn_slot: list[bool] | None,
) -> None:
    """Handle `tunnel_open` / `tunnel_ls` / `tunnel_close` / `tunnel_extend` off the main thread."""
    bound_host = srv.bound_host
    if op == 'tunnel_ls':
        filter_host, err = _resolve_tunnel_target_host(bound_host, req, allow_all_for_local=True)
        if err:
            srv._send_json(conn, {'ok': False, 'error': err})
            return
        res = mux_tunnels.list_tunnels(caller_host=bound_host, host=filter_host or None)
        srv._send_json(conn, res)
        return

    if op == 'tunnel_close':
        if bool(req.get('all')):
            filter_host, err = _resolve_tunnel_target_host(bound_host, req, allow_all_for_local=True)
            if err:
                srv._send_json(conn, {'ok': False, 'error': err})
                return
            res = mux_tunnels.close_all_tunnels(caller_host=bound_host, host=filter_host or None)
            srv._send_json(conn, res)
            return
        tid = str(req.get('id') or '').strip()
        if not tid:
            srv._send_json(conn, {'ok': False, 'error': 'missing tunnel id (or pass --all)'})
            return
        _filter_host, err = _resolve_tunnel_target_host(bound_host, req, allow_all_for_local=True)
        if err:
            srv._send_json(conn, {'ok': False, 'error': err})
            return
        res = mux_tunnels.close_tunnel(tid, caller_host=bound_host)
        srv._send_json(conn, res)
        return

    if op == 'tunnel_extend':
        tid = str(req.get('id') or '').strip()
        if not tid:
            srv._send_json(conn, {'ok': False, 'error': 'missing tunnel id'})
            return
        _filter_host, err = _resolve_tunnel_target_host(bound_host, req, allow_all_for_local=True)
        if err:
            srv._send_json(conn, {'ok': False, 'error': err})
            return
        res = mux_tunnels.extend_tunnel(tid, caller_host=bound_host, ttl=req.get('ttl'))
        srv._send_json(conn, res)
        return

    # op == 'tunnel_open'
    target_host, err = _resolve_tunnel_target_host(bound_host, req, allow_all_for_local=False)
    if err:
        srv._send_json(conn, {'ok': False, 'error': err})
        return

    want_wait = bool(req.get('wait'))
    waiter_slot_held = False
    if want_wait:
        if not srv._waiter_sem.acquire(blocking=False):
            srv._send_json(conn, {'ok': False, 'error': 'too many concurrent waiting requests'})
            return
        waiter_slot_held = True
        if conn_slot is not None and conn_slot[0]:
            conn_slot[0] = False
            srv._conn_sem.release()

    try:
        res = mux_tunnels.open_tunnel(
            host=target_host,
            direction=str(req.get('direction') or ''),
            target_port=req.get('target_port'),
            bind_port=req.get('bind_port'),
            ttl=req.get('ttl'),
            label=str(req.get('label') or ''),
            caller_host=bound_host,
            caller_session=str(req.get('caller_session') or ''),
        )
        should_notify = bool(res.pop('_notify', False))
        if not res.get('ok'):
            srv._send_json(conn, res)
            return
        tunnel = res.get('tunnel') or {}
        if should_notify:
            with suppress(Exception):
                _notify_tunnel_opened(boss, tunnel)
        if want_wait:
            res['waiting'] = True
        tid = str(tunnel.get('id') or '')
        try:
            srv._send_json(conn, res)
        except OSError:
            if want_wait and tid:
                mux_tunnels.close_tunnel(tid, caller_host=bound_host)
            return
        if not want_wait:
            return
        wait_ev = mux_tunnels.get_wait_event(tid)
        if wait_ev is None:
            return
        # Hold connection open until caller disconnects/closes or tunnel ends/expires.
        while not srv._stop.is_set() and not wait_ev.is_set():
            mux_tunnels.reap_and_poll()
            if wait_ev.is_set():
                break
            try:
                rlist, _, _ = select.select([conn], [], [], 0.5)
            except (OSError, ValueError):
                break
            if rlist:
                try:
                    data = conn.recv(64)
                except OSError:
                    data = b''
                if not data:
                    break
        if wait_ev.is_set():
            cur = mux_tunnels.get_tunnel(tid, caller_host=bound_host)
            reason = 'dropped' if (cur and cur.get('status') == mux_tunnels.STATUS_DROPPED) else 'closed'
            with suppress(OSError):
                srv._send_json(conn, {'event': reason, 'id': tid, 'tunnel': cur})
        else:
            mux_tunnels.close_tunnel(tid, caller_host=bound_host)
    finally:
        if waiter_slot_held:
            srv._waiter_sem.release()


def _handle_hosts_conn(boss: Any, bound_host: str) -> dict[str, Any]:
    """List hosts reachable from `bound_host` according to `[ctl]` policy (worker thread)."""
    ok, counts_res = _run_on_main_thread(
        boss,
        _snapshot_all_host_window_counts,
        timeout=MAIN_THREAD_TIMEOUT_SECS,
    )
    if not ok:
        return {'ok': False, 'error': str(counts_res)}
    open_counts: dict[str, int] = counts_res if isinstance(counts_res, dict) else {}

    with _LOCK:
        srv_hosts = list(_STORE.servers.keys())

    cands: list[str] = []
    seen: set[str] = set()

    def _add_cand(raw_h: str) -> None:
        h = (raw_h or '').strip()
        if not h:
            return
        norm = 'local' if ssh_util.is_local_host(h) else h
        if norm != 'local' and not ssh_util.is_valid_host(norm):
            return
        if norm not in seen:
            seen.add(norm)
            cands.append(norm)

    _add_cand(bound_host)
    _add_cand('local')
    for h in open_counts:
        _add_cand(h)
    for h in srv_hosts:
        _add_cand(h)
    for h in mux_config.ctl_configured_target_hosts(bound_host):
        _add_cand(h)

    # For local callers (or remote callers explicitly granted wildcard targets), also discover
    # concrete hosts configured in statusbar.host_aliases / transport.hosts.
    allow_wildcard_discover = (
        bound_host == 'local'
        or mux_config.is_ctl_cross_host_allowed(bound_host, '__kmux_wildcard_probe__', 'ls')
    )
    if allow_wildcard_discover:
        cfg = mux_config.load_config()
        aliases = (cfg.get('statusbar') or {}).get('host_aliases') or {}
        if isinstance(aliases, dict):
            for h in aliases:
                hs = str(h or '').strip()
                if hs and '*' not in hs and '?' not in hs and '[' not in hs:
                    _add_cand(hs)
        thosts = (cfg.get('transport') or {}).get('hosts') or {}
        if isinstance(thosts, dict):
            for h in thosts:
                hs = str(h or '').strip()
                if hs and '*' not in hs and '?' not in hs and '[' not in hs:
                    _add_cand(mux_config.resolve_host_alias(hs))

    rows: list[dict[str, Any]] = []
    for h in cands:
        is_cur = _host_matches(h, bound_host)
        if not is_cur and not mux_config.is_ctl_cross_host_allowed(bound_host, h, 'ls'):
            continue
        win_count = int(open_counts.get(h, 0))
        if h == 'local' or is_cur or win_count > 0:
            connected = True
        else:
            connected = bool(ssh_util.is_host_connected(h, timeout=0.6))
        alias = 'local' if h == 'local' else (mux_config.display_host_alias(h) or h)
        rows.append({
            'host': h,
            'alias': alias,
            'is_current': is_cur,
            'windows': win_count,
            'connected': connected,
            'allowed_ops': mux_config.ctl_allowed_ops_for_target(bound_host, h),
        })

    rows.sort(
        key=lambda r: (
            0 if r['is_current'] else 1,
            0 if r['host'] == 'local' else 1,
            0 if r['connected'] else 1,
            str(r['alias']).lower(),
            str(r['host']).lower(),
        )
    )
    return {
        'ok': True,
        'caller_host': bound_host,
        'hosts': rows,
    }


def _collect_remote_host_panes(target_host: str) -> tuple[list[dict[str, Any]] | None, str]:
    """Query pane inventory on remote `target_host` via `kmux ls --all --json` (or `zmx list` fallback)."""
    remote_cmd = (
        'export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"; '
        'KMUX=""; '
        'for b in "$(command -v kmux 2>/dev/null)" "$HOME/.local/bin/kmux"; do '
        '[ -n "$b" ] && [ -x "$b" ] && { KMUX="$b"; break; }; done; '
        'if [ -n "$KMUX" ]; then exec "$KMUX" ls --all --json; fi; '
        f'{zmx.REMOTE_ZMX_FIND_SH}; '
        '[ -n "$ZMX" ] || { echo "kmux and zmx not found on remote host" >&2; exit 127; }; '
        'printf "__KMUX_ZMX_LIST__\\n"; '
        'exec "$ZMX" list'
    )
    res = ssh_util.run_remote_cmd(
        target_host,
        remote_cmd,
        mux_only=False,
        batch_mode=True,
        connect_timeout=4,
        timeout=10.0,
    )
    if not res.ok:
        err = (res.stderr or res.stdout or '').strip()
        return (None, err or f'failed to list panes on {target_host} (exit {res.returncode})')
    out = res.stdout or ''
    if out.startswith('__KMUX_ZMX_LIST__\n'):
        detailed = zmx.parse_zmx_list_detailed(out.split('\n', 1)[1])
        rows: list[dict[str, Any]] = []
        for sess, info in sorted(detailed.items()):
            kv = info.get('kv') or {}
            parsed_pty = zmx.parse_pty_name(sess)
            ws_id = str(kv.get('ws_id') or (parsed_pty[0] if parsed_pty else '')).strip()
            rows.append({
                'ws_id': ws_id,
                'ws_name': ws_id or 'zmx',
                'tab_idx': 0,
                'tab_title': '',
                'pane_id': None,
                'session': sess,
                'cwd': kmux_ctl._parse_zmx_cwd_value(kv.get('cwd')),
                'shell_pid': int(info.get('pid') or 0),
                'fg_cmd': str(kv.get('cmd') or ''),
                'fg_pid': 0,
                'live': True,
                'attached': bool(info.get('status') == 'attached'),
                'is_current': False,
                'is_active_tab': False,
                'is_active_pane': False,
            })
        return (rows, '')
    try:
        parsed = json.loads(out)
    except Exception as exc:
        return (None, f'invalid JSON from remote kmux ls on {target_host}: {exc}')
    if not isinstance(parsed, dict) or not parsed.get('ok'):
        err = str(parsed.get('error') or 'remote kmux ls failed') if isinstance(parsed, dict) else 'invalid reply'
        return (None, err)
    panes = parsed.get('panes')
    if not isinstance(panes, list):
        return ([], '')
    return ([p for p in panes if isinstance(p, dict)], '')


def _handle_ls_conn(
    boss: Any,
    bound_host: str,
    target_host: str,
    is_cross_host: bool,
    req: dict[str, Any],
) -> dict[str, Any]:
    """List panes on `target_host` (local or remote), merging live Kitty window metadata."""
    ok, wins_res = _run_on_main_thread(
        boss,
        lambda b: _snapshot_host_windows(b, target_host),
        timeout=MAIN_THREAD_TIMEOUT_SECS,
    )
    if not ok:
        return {'ok': False, 'error': str(wins_res)}
    live_wins: list[dict[str, Any]] = wins_res if isinstance(wins_res, list) else []
    host_alias = 'local' if target_host == 'local' else (mux_config.display_host_alias(target_host) or target_host)

    # Lightweight fast-path (e.g. local `kmux ls --with-status`): return only live
    # Kitty window metadata (including OSC 7501 `program_status`) without spawning
    # local `zmx` or SSHing back to a remote host.
    if bool(req.get('windows_only')):
        return {
            'ok': True,
            'host': target_host,
            'host_alias': host_alias,
            'windows': live_wins,
        }

    include_all = True if is_cross_host else bool(req.get('all'))
    if target_host == 'local':
        rows = kmux_ctl.collect_local_panes(
            include_all=include_all,
            cur_sess='' if is_cross_host else str(req.get('caller_session') or '').strip(),
            cur_ws='' if is_cross_host else str(req.get('caller_ws_id') or '').strip(),
            zmx_bin=zmx.find_local_zmx(),
            zmx_env=zmx.local_zmx_env(),
        )
    else:
        remote_rows, err = _collect_remote_host_panes(target_host)
        if remote_rows is None:
            return {'ok': False, 'error': err}
        rows = remote_rows
        if not include_all:
            caller_ws = str(req.get('caller_ws_id') or '').strip()
            if caller_ws:
                rows = [r for r in rows if str(r.get('ws_id') or '') == caller_ws]

    live_by_sess: dict[str, dict[str, Any]] = {}
    for lw in live_wins:
        s = str(lw.get('session') or '').strip()
        if not s:
            continue
        prev = live_by_sess.get(s)
        if prev is None or (prev.get('program_status') is None and lw.get('program_status') is not None):
            live_by_sess[s] = lw

    seen_sessions: set[str] = set()
    merged: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        sess = str(item.get('session') or '').strip()
        if sess:
            seen_sessions.add(sess)
        item['host'] = target_host
        item['host_alias'] = host_alias
        item['managed'] = True
        item['target'] = sess
        if is_cross_host:
            item['is_current'] = False
        lw = live_by_sess.get(sess) if sess else None
        if lw is not None:
            item['window_id'] = lw['window_id']
            item['tab_id'] = lw['tab_id']
            item['os_window_id'] = lw['os_window_id']
            if not item.get('tab_title') and lw.get('tab_title'):
                item['tab_title'] = lw['tab_title']
            if not item.get('cwd') and lw.get('cwd'):
                item['cwd'] = lw['cwd']
            if not item.get('fg_cmd') and lw.get('fg_cmd'):
                item['fg_cmd'] = lw['fg_cmd']
            if lw.get('program_status') is not None:
                item['program_status'] = lw['program_status']
        merged.append(item)

    # Append live Kitty windows on target_host not represented in workspace/zmx panes
    # (e.g. ad-hoc non-zmx local Kitty panes), addressable via `win:<window_id>`.
    for lw in live_wins:
        sess = str(lw.get('session') or '').strip()
        if sess and sess in seen_sessions:
            continue
        wid = int(lw.get('window_id') or 0)
        if wid <= 0:
            continue
        extra_item: dict[str, Any] = {
            'host': target_host,
            'host_alias': host_alias,
            'ws_id': lw.get('ws_id') or '',
            'ws_name': lw.get('ws_name') or 'kitty',
            'tab_idx': int(lw.get('tab_idx') or 0),
            'tab_title': lw.get('tab_title') or '',
            'pane_id': None,
            'session': sess,
            'target': sess or f'win:{wid}',
            'window_id': wid,
            'tab_id': lw.get('tab_id'),
            'os_window_id': lw.get('os_window_id'),
            'cwd': lw.get('cwd') or '',
            'shell_pid': 0,
            'fg_cmd': lw.get('fg_cmd') or '',
            'fg_pid': 0,
            'live': True,
            'attached': True,
            'managed': bool(sess),
            'is_current': False,
            'is_active_tab': bool(lw.get('is_active_tab')),
            'is_active_pane': bool(lw.get('is_active_pane')),
        }
        if lw.get('program_status') is not None:
            extra_item['program_status'] = lw['program_status']
        merged.append(extra_item)

    return {
        'ok': True,
        'host': target_host,
        'host_alias': host_alias,
        'panes': merged,
    }


def _resolve_window_for_pane_io(
    boss: Any,
    target_host: str,
    wid_target: int,
    *,
    capture_opts: dict[str, Any] | None = None,
    send_bytes: bytes | None = None,
) -> dict[str, Any]:
    """Resolve a Kitty window on `target_host` for capture/send/wait (main thread)."""
    found = _resolve_target_window(boss, target_host, str(wid_target), include_workspace_names=False)
    if found is None:
        return {'ok': False, 'error': f'target win:{wid_target} not found on host {target_host}'}
    _tm, _t, w = found
    if getattr(w, 'destroyed', False):
        return {'ok': False, 'error': f'target win:{wid_target} is closed'}
    ident = registry.resolve_pane_identity(w) or {}
    sess = str(ident.get('session') or '').strip()
    if sess and zmx.is_valid_session_name(sess):
        return {'ok': True, 'session': sess, 'window_id': int(w.id)}

    if capture_opts is not None:
        as_text_fn = getattr(w, 'as_text', None)
        if not callable(as_text_fn):
            return {'ok': False, 'error': 'window does not support text capture'}
        try:
            text = as_text_fn(
                as_ansi=bool(capture_opts.get('ansi')),
                add_history=(not bool(capture_opts.get('screen'))),
            ) or ''
        except Exception as err:
            return {'ok': False, 'error': f'window text capture failed: {err}'}
        text_s = str(text)
        if not bool(capture_opts.get('screen')) and text_s:
            # Match `zmx history`: trim trailing blank viewport padding rows so `--lines N`
            # returns the last N lines of real output rather than empty screen rows.
            raw_lines = text_s.splitlines()
            while raw_lines and not re.sub(r'\x1b\[[0-9;?]*[A-Za-z]', '', raw_lines[-1]).strip():
                raw_lines.pop()
            text_s = ('\n'.join(raw_lines) + '\n') if raw_lines else ''
        return {'ok': True, 'session': '', 'window_id': int(w.id), 'output': text_s}

    if send_bytes is not None:
        write_fn = getattr(w, 'write_to_child', None)
        if not callable(write_fn):
            return {'ok': False, 'error': 'window does not support write_to_child'}
        try:
            write_fn(send_bytes)
        except Exception as err:
            return {'ok': False, 'error': f'window write_to_child failed: {err}'}
        return {'ok': True, 'session': '', 'window_id': int(w.id), 'bytes': len(send_bytes)}

    return {'ok': True, 'session': '', 'window_id': int(w.id)}


def _slice_and_bound_capture(output: str, lines: int) -> tuple[str, bool]:
    out = output or ''
    if lines > 0 and out:
        out = '\n'.join(out.splitlines()[-lines:]) + '\n'
    encoded = out.encode('utf-8', errors='replace')
    if len(encoded) <= MAX_CAPTURE_OUTPUT_BYTES:
        return (out, False)
    tail_bytes = encoded[-MAX_CAPTURE_OUTPUT_BYTES:]
    return (tail_bytes.decode('utf-8', errors='ignore'), True)


def _handle_capture_conn(
    boss: Any,
    bound_host: str,
    target_host: str,
    req: dict[str, Any],
) -> dict[str, Any]:
    """Capture scrollback/screen text from a pane on `target_host` (worker thread)."""
    raw_target = str(req.get('target') or req.get('session') or '').strip()
    if not raw_target:
        return {'ok': False, 'error': 'missing target session or window id'}
    ansi = bool(req.get('ansi'))
    screen = bool(req.get('screen'))

    raw_scrollback = req.get('scrollback')
    scrollback: int | None = None
    if raw_scrollback is not None:
        if isinstance(raw_scrollback, bool):
            return {'ok': False, 'error': 'invalid scrollback'}
        try:
            sb_val = int(raw_scrollback)
        except (TypeError, ValueError):
            return {'ok': False, 'error': 'invalid scrollback'}
        if sb_val < 0 or sb_val > 100000:
            return {'ok': False, 'error': 'scrollback out of range (0..100000)'}
        scrollback = sb_val

    raw_lines = req.get('lines', 0)
    if isinstance(raw_lines, bool):
        return {'ok': False, 'error': 'invalid lines'}
    try:
        lines = int(raw_lines or 0)
    except (TypeError, ValueError):
        return {'ok': False, 'error': 'invalid lines'}
    if lines < 0 or lines > 100000:
        return {'ok': False, 'error': 'lines out of range (0..100000)'}

    session = ''
    wid_target = _parse_window_id_target(raw_target)
    if wid_target is not None:
        ok, win_res = _run_on_main_thread(
            boss,
            lambda b: _resolve_window_for_pane_io(
                b,
                target_host,
                wid_target,
                capture_opts={'ansi': ansi, 'screen': screen},
            ),
            timeout=MAIN_THREAD_TIMEOUT_SECS,
        )
        if not ok:
            return {'ok': False, 'error': str(win_res)}
        if not isinstance(win_res, dict) or not win_res.get('ok'):
            return win_res if isinstance(win_res, dict) else {'ok': False, 'error': 'capture failed'}
        if 'output' in win_res:
            bounded, trunc = _slice_and_bound_capture(str(win_res['output']), lines)
            return {
                'ok': True,
                'host': target_host,
                'target': raw_target,
                'session': '',
                'window_id': win_res.get('window_id'),
                'output': bounded,
                'truncated': trunc,
            }
        session = str(win_res.get('session') or '').strip()
    else:
        if not zmx.is_valid_session_name(raw_target):
            return {'ok': False, 'error': f'invalid session or window target: {raw_target!r}'}
        session = raw_target

    if target_host == 'local':
        zmx_bin = zmx.find_local_zmx()
        if not zmx_bin:
            return {'ok': False, 'error': 'local zmx not found'}
        cmd = [zmx_bin, 'history', session]
        if ansi:
            cmd.append('--vt')
        if screen:
            cmd.append('--screen')
        if scrollback is not None:
            cmd.extend(['--scrollback', str(scrollback)])
        try:
            res = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10.0,
                env=zmx.local_zmx_env(),
                check=False,
            )
        except Exception as err:
            return {'ok': False, 'error': str(err)}
        if res.returncode != 0:
            err_msg = (res.stderr or f'zmx history failed ({res.returncode})').strip()
            return {'ok': False, 'error': err_msg}
        raw_out = res.stdout or ''
    else:
        flags: list[str] = []
        if ansi:
            flags.append('--vt')
        if screen:
            flags.append('--screen')
        if scrollback is not None:
            flags.extend(['--scrollback', str(scrollback)])
        flag_str = (' ' + ' '.join(flags)) if flags else ''
        remote_cmd = (
            f'{zmx.REMOTE_ZMX_FIND_SH}; '
            '[ -n "$ZMX" ] || { echo "zmx not found" >&2; exit 127; }; '
            f'exec "$ZMX" history {shlex.quote(session)}{flag_str}'
        )
        rres = ssh_util.run_remote_cmd(
            target_host,
            remote_cmd,
            mux_only=False,
            batch_mode=True,
            connect_timeout=4,
            timeout=12.0,
        )
        if not rres.ok:
            err_msg = (rres.stderr or f'remote zmx history failed ({rres.returncode})').strip()
            return {'ok': False, 'error': err_msg}
        raw_out = rres.stdout or ''

    bounded, trunc = _slice_and_bound_capture(raw_out, lines)
    return {
        'ok': True,
        'host': target_host,
        'target': raw_target,
        'session': session,
        'output': bounded,
        'truncated': trunc,
    }


def _handle_send_conn(
    boss: Any,
    bound_host: str,
    target_host: str,
    req: dict[str, Any],
) -> dict[str, Any]:
    """Send raw bytes or text to a pane PTY on `target_host` (worker thread)."""
    raw_target = str(req.get('target') or req.get('session') or '').strip()
    if not raw_target:
        return {'ok': False, 'error': 'missing target session or window id'}

    if 'data_b64' in req and req['data_b64'] is not None:
        raw_b64 = req['data_b64']
        if not isinstance(raw_b64, str):
            return {'ok': False, 'error': 'data_b64 must be a base64 string'}
        try:
            payload_bytes = base64.b64decode(raw_b64.encode('ascii'), validate=True)
        except Exception:
            return {'ok': False, 'error': 'invalid data_b64 payload'}
    elif 'text' in req and req['text'] is not None:
        raw_text = req['text']
        if not isinstance(raw_text, str):
            return {'ok': False, 'error': 'text must be a string'}
        payload_bytes = raw_text.encode('utf-8')
        if not bool(req.get('no_enter')):
            payload_bytes += b'\r'
    else:
        return {'ok': False, 'error': 'missing data_b64 or text payload'}

    if len(payload_bytes) > MAX_SEND_PAYLOAD_BYTES:
        return {'ok': False, 'error': f'send payload too large (max {MAX_SEND_PAYLOAD_BYTES} bytes)'}

    session = ''
    wid_target = _parse_window_id_target(raw_target)
    if wid_target is not None:
        ok, win_res = _run_on_main_thread(
            boss,
            lambda b: _resolve_window_for_pane_io(
                b,
                target_host,
                wid_target,
                send_bytes=payload_bytes,
            ),
            timeout=MAIN_THREAD_TIMEOUT_SECS,
        )
        if not ok:
            return {'ok': False, 'error': str(win_res)}
        if not isinstance(win_res, dict) or not win_res.get('ok'):
            return win_res if isinstance(win_res, dict) else {'ok': False, 'error': 'send failed'}
        if 'bytes' in win_res:
            return {
                'ok': True,
                'host': target_host,
                'target': raw_target,
                'session': '',
                'window_id': win_res.get('window_id'),
                'bytes': int(win_res['bytes']),
            }
        session = str(win_res.get('session') or '').strip()
    else:
        if not zmx.is_valid_session_name(raw_target):
            return {'ok': False, 'error': f'invalid session or window target: {raw_target!r}'}
        session = raw_target

    if target_host == 'local':
        zmx_bin = zmx.find_local_zmx()
        if not zmx_bin:
            return {'ok': False, 'error': 'local zmx not found'}
        try:
            res = subprocess.run(
                [zmx_bin, 'send', session],
                input=payload_bytes,
                capture_output=True,
                timeout=10.0,
                env=zmx.local_zmx_env(),
                check=False,
            )
        except Exception as err:
            return {'ok': False, 'error': str(err)}
        if res.returncode != 0:
            err_msg = (res.stderr.decode('utf-8', errors='replace') if res.stderr else '').strip()
            return {'ok': False, 'error': err_msg or f'zmx send failed ({res.returncode})'}
    else:
        b64_str = base64.b64encode(payload_bytes).decode('ascii')
        py_send = (
            'import base64,subprocess,sys;'
            'p=subprocess.run([sys.argv[1],"send",sys.argv[2]],'
            'input=base64.b64decode(sys.stdin.buffer.read()));'
            'sys.exit(p.returncode)'
        )
        remote_cmd = (
            f'{zmx.REMOTE_ZMX_FIND_SH}; '
            '[ -n "$ZMX" ] || { echo "zmx not found" >&2; exit 127; }; '
            f'if command -v python3 >/dev/null 2>&1; then '
            f'exec python3 -c {shlex.quote(py_send)} "$ZMX" {shlex.quote(session)}; '
            f'else base64 -d | "$ZMX" send {shlex.quote(session)}; fi'
        )
        rres = ssh_util.run_remote_cmd(
            target_host,
            remote_cmd,
            input_text=b64_str,
            mux_only=False,
            batch_mode=True,
            connect_timeout=4,
            timeout=12.0,
        )
        if not rres.ok:
            err_msg = (rres.stderr or f'remote zmx send failed ({rres.returncode})').strip()
            return {'ok': False, 'error': err_msg}

    return {
        'ok': True,
        'host': target_host,
        'target': raw_target,
        'session': session,
        'bytes': len(payload_bytes),
    }


def _handle_wait_conn(
    boss: Any,
    bound_host: str,
    target_host: str,
    req: dict[str, Any],
    srv: '_HostCtlServer',
    conn_slot: list[bool] | None,
) -> dict[str, Any]:
    """Wait for a zmx session task to complete on `target_host` (worker thread)."""
    raw_target = str(req.get('target') or req.get('session') or '').strip()
    if not raw_target:
        return {'ok': False, 'error': 'missing target session'}

    raw_timeout = req.get('timeout', DEFAULT_WAIT_CMD_TIMEOUT_SECS)
    if isinstance(raw_timeout, bool):
        return {'ok': False, 'error': 'invalid timeout'}
    try:
        wait_timeout = float(raw_timeout if raw_timeout is not None else DEFAULT_WAIT_CMD_TIMEOUT_SECS)
    except (TypeError, ValueError):
        return {'ok': False, 'error': 'invalid timeout'}
    if not math.isfinite(wait_timeout) or wait_timeout <= 0:
        return {'ok': False, 'error': 'invalid timeout'}
    wait_timeout = min(MAX_WAIT_TIMEOUT_SECS, wait_timeout)

    session = ''
    wid_target = _parse_window_id_target(raw_target)
    if wid_target is not None:
        ok, win_res = _run_on_main_thread(
            boss,
            lambda b: _resolve_window_for_pane_io(b, target_host, wid_target),
            timeout=MAIN_THREAD_TIMEOUT_SECS,
        )
        if not ok:
            return {'ok': False, 'error': str(win_res)}
        if not isinstance(win_res, dict) or not win_res.get('ok'):
            return win_res if isinstance(win_res, dict) else {'ok': False, 'error': 'wait target not found'}
        session = str(win_res.get('session') or '').strip()
        if not session:
            return {'ok': False, 'error': f'target {raw_target!r} is not a zmx-backed session'}
    else:
        if not zmx.is_valid_session_name(raw_target):
            return {'ok': False, 'error': f'invalid session name: {raw_target!r}'}
        session = raw_target

    if not srv._waiter_sem.acquire(blocking=False):
        return {'ok': False, 'error': 'too many concurrent waiting requests'}
    try:
        # Release normal RPC connection slot before parking in `zmx wait`.
        if conn_slot is not None and conn_slot[0]:
            conn_slot[0] = False
            srv._conn_sem.release()

        if target_host == 'local':
            zmx_bin = zmx.find_local_zmx()
            if not zmx_bin:
                return {'ok': False, 'error': 'local zmx not found'}
            try:
                res = subprocess.run(
                    [zmx_bin, 'wait', session],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=wait_timeout,
                    env=zmx.local_zmx_env(),
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return {'ok': False, 'timed_out': True, 'error': 'wait timed out'}
            except Exception as err:
                return {'ok': False, 'error': str(err)}
            if res.returncode != 0:
                err_msg = (res.stderr or res.stdout or f'zmx wait failed ({res.returncode})').strip()
                return {'ok': False, 'exit_code': res.returncode, 'error': err_msg}
            return {
                'ok': True,
                'host': target_host,
                'target': raw_target,
                'session': session,
                'exit_code': 0,
            }

        remote_cmd = (
            f'{zmx.REMOTE_ZMX_FIND_SH}; '
            '[ -n "$ZMX" ] || { echo "zmx not found" >&2; exit 127; }; '
            f'exec "$ZMX" wait {shlex.quote(session)}'
        )
        deadline = time.monotonic() + wait_timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return {'ok': False, 'timed_out': True, 'error': 'wait timed out'}
            slice_t = min(remaining, 55.0)
            rres = ssh_util.run_remote_cmd(
                target_host,
                remote_cmd,
                mux_only=False,
                batch_mode=True,
                connect_timeout=4,
                timeout=slice_t,
            )
            if rres.timed_out:
                if deadline - time.monotonic() > 0.2:
                    continue
                return {'ok': False, 'timed_out': True, 'error': 'wait timed out'}
            if not rres.ok:
                err_msg = (rres.stderr or rres.stdout or f'remote zmx wait failed ({rres.returncode})').strip()
                return {'ok': False, 'exit_code': rres.returncode, 'error': err_msg}
            return {
                'ok': True,
                'host': target_host,
                'target': raw_target,
                'session': session,
                'exit_code': 0,
            }
    finally:
        srv._waiter_sem.release()


def _handle_request_on_main(
    boss: Any,
    bound_host: str,
    req: dict[str, Any],
    wait_token: str = '',
    *,
    caller_host: str = '',
) -> dict[str, Any]:
    op = str(req.get('op') or '').strip().lower().replace('-', '_')
    eff_caller = caller_host or bound_host
    eff_host = bound_host
    eff_req = req
    if op == 'signal':
        return _op_signal(boss, eff_caller, req)
    if req.get('target_host') or req.get('host'):
        resolved_host, is_cross, host_err = _resolve_request_host(eff_caller, req, op)
        if host_err:
            return {'ok': False, 'error': host_err}
        eff_host = resolved_host
        if is_cross:
            eff_req = _sanitize_cross_host_req(req)
            if op in ('close', 'set_var') and not str(eff_req.get('target') or '').strip():
                return {'ok': False, 'error': f'cross-host {op} requires an explicit target'}
    if op == 'ping':
        return _op_ping(boss, eff_host, caller_host=eff_caller)
    if op == 'focus':
        return _op_focus(boss, eff_host, eff_req)
    if op == 'close':
        return _op_close(boss, eff_host, eff_req)
    if op == 'set_var':
        return _op_set_var(boss, eff_host, eff_req)
    if op in ('new_tab', 'split', 'overlay'):
        return _op_launch(boss, eff_host, op, eff_req, wait_token=wait_token)
    return {'ok': False, 'error': f'unknown op {op!r}'}


MAX_CONCURRENT_WAITERS = 64


class _HostCtlServer:
    """One host-scoped Unix domain socket server running in a daemon accept thread."""

    def __init__(self, bound_host: str, sock_path: str) -> None:
        self.bound_host = bound_host
        self.sock_path = sock_path
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # E-6a: Per-host connection & waiter budgets so a remote host's --wait or
        # idle connections can NEVER starve local helper signals or another host.
        self._conn_sem = threading.BoundedSemaphore(MAX_CONCURRENT_CONNS)
        self._waiter_sem = threading.BoundedSemaphore(MAX_CONCURRENT_WAITERS)

    def start(self) -> bool:
        try:
            os.makedirs(os.path.dirname(self.sock_path), mode=0o700, exist_ok=True)
            with suppress(OSError):
                if os.path.exists(self.sock_path):
                    os.unlink(self.sock_path)
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.bind(self.sock_path)
            with suppress(OSError):
                os.chmod(self.sock_path, 0o600)
            s.listen(16)
            s.settimeout(1.0)
            self._sock = s
            self._thread = threading.Thread(
                target=self._serve_loop,
                name=f'kitty-mux-ctl-{safe_host_slug(self.bound_host)}',
                daemon=True,
            )
            self._thread.start()
            return True
        except OSError:
            return False

    def stop(self) -> None:
        self._stop.set()
        if self._sock is not None:
            with suppress(OSError):
                self._sock.close()
            self._sock = None
        with suppress(OSError):
            if os.path.exists(self.sock_path):
                os.unlink(self.sock_path)

    def _serve_loop(self) -> None:
        while not self._stop.is_set():
            s = self._sock
            if s is None:
                break
            try:
                conn, _ = s.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            if not self._conn_sem.acquire(blocking=False):
                with suppress(OSError):
                    self._send_json(conn, {'ok': False, 'error': 'too many concurrent connections'})
                    conn.close()
                continue
            try:
                threading.Thread(
                    target=self._handle_conn_bounded,
                    args=(conn,),
                    name='kitty-mux-ctl-req',
                    daemon=True,
                ).start()
            except Exception:
                self._conn_sem.release()
                with suppress(OSError):
                    conn.close()

    def _handle_conn_bounded(self, conn: socket.socket) -> None:
        _dispatch_server_conn_bounded(self, conn)

    def _handle_conn(self, conn: socket.socket, conn_slot: list[bool] | None = None) -> None:
        _dispatch_server_conn(self, conn, conn_slot)

    @staticmethod
    def _send_json(conn: socket.socket, payload: dict[str, Any]) -> None:
        raw = (json.dumps(payload, separators=(',', ':')) + '\n').encode('utf-8')
        conn.sendall(raw)


def _dispatch_server_conn_bounded(srv: _HostCtlServer, conn: socket.socket) -> None:
    conn_slot = [True]
    try:
        _dispatch_server_conn(srv, conn, conn_slot)
    finally:
        if conn_slot[0]:
            conn_slot[0] = False
            srv._conn_sem.release()


def _dispatch_server_conn(
    srv: _HostCtlServer,
    conn: socket.socket,
    conn_slot: list[bool] | None = None,
) -> None:
    wait_token = ''
    waiter: _Waiter | None = None
    waiter_slot_held = False
    try:
        conn.settimeout(5.0)
        buf = b''
        too_large = False
        while b'\n' not in buf:
            chunk = conn.recv(4096)
            if not chunk:
                break
            buf += chunk
            if len(buf) > MAX_REQUEST_BYTES:
                too_large = True
                break
        if too_large:
            srv._send_json(conn, {'ok': False, 'error': 'request too large'})
            return
        line = buf.split(b'\n', 1)[0].decode('utf-8', errors='replace').strip()
        if not line:
            srv._send_json(conn, {'ok': False, 'error': 'empty request'})
            return
        try:
            req = json.loads(line)
        except Exception:
            srv._send_json(conn, {'ok': False, 'error': 'invalid json'})
            return
        if not isinstance(req, dict):
            srv._send_json(conn, {'ok': False, 'error': 'request must be a JSON object'})
            return

        op = str(req.get('op') or '').strip().lower().replace('-', '_')
        boss = _STORE.boss_ref[0]
        if boss is None:
            srv._send_json(conn, {'ok': False, 'error': 'Kitty boss not ready'})
            return

        if op == 'hosts':
            hosts_res = _handle_hosts_conn(boss, srv.bound_host)
            srv._send_json(conn, hosts_res)
            return

        if op in ('tunnel_open', 'tunnel_ls', 'tunnel_close', 'tunnel_extend'):
            _handle_tunnel_conn(boss, srv, conn, op, req, conn_slot)
            return

        target_host, is_cross_host, host_err = _resolve_request_host(srv.bound_host, req, op)
        if host_err:
            srv._send_json(conn, {'ok': False, 'error': host_err})
            return

        eff_req = _sanitize_cross_host_req(req) if is_cross_host else dict(req)
        eff_req.pop('target_host', None)
        eff_req.pop('host', None)

        if is_cross_host and op in ('close', 'set_var') and not str(eff_req.get('target') or '').strip():
            srv._send_json(conn, {'ok': False, 'error': f'cross-host {op} requires an explicit target'})
            return

        if op == 'ls':
            ls_res = _handle_ls_conn(boss, srv.bound_host, target_host, is_cross_host, eff_req)
            with suppress(OSError):
                conn.settimeout(LARGE_SEND_TIMEOUT_SECS)
            srv._send_json(conn, ls_res)
            return

        if op == 'capture':
            cap_res = _handle_capture_conn(boss, srv.bound_host, target_host, eff_req)
            with suppress(OSError):
                conn.settimeout(LARGE_SEND_TIMEOUT_SECS)
            srv._send_json(conn, cap_res)
            return

        if op == 'send':
            send_res = _handle_send_conn(boss, srv.bound_host, target_host, eff_req)
            srv._send_json(conn, send_res)
            return

        if op == 'wait':
            wait_res = _handle_wait_conn(boss, srv.bound_host, target_host, eff_req, srv, conn_slot)
            srv._send_json(conn, wait_res)
            return

        want_wait = bool(eff_req.get('wait')) and op in ('new_tab', 'split', 'overlay')
        wait_timeout = MAX_WAIT_TIMEOUT_SECS
        if want_wait:
            raw_wt = eff_req.get('wait_timeout', MAX_WAIT_TIMEOUT_SECS)
            if isinstance(raw_wt, bool):
                srv._send_json(conn, {'ok': False, 'error': 'invalid wait_timeout'})
                return
            try:
                wt_f = float(raw_wt)
            except (ValueError, TypeError):
                srv._send_json(conn, {'ok': False, 'error': 'invalid wait_timeout'})
                return
            if not math.isfinite(wt_f) or wt_f <= 0:
                srv._send_json(conn, {'ok': False, 'error': 'invalid wait_timeout'})
                return
            if not srv._waiter_sem.acquire(blocking=False):
                srv._send_json(conn, {'ok': False, 'error': 'too many concurrent waiting requests'})
                return
            waiter_slot_held = True
            wait_timeout = min(MAX_WAIT_TIMEOUT_SECS, wt_f)
            wait_token = uuid.uuid4().hex[:12]
            waiter = _Waiter(wait_token)
            with _LOCK:
                _STORE.waiters[wait_token] = waiter

        if op == 'screenshot':
            shot_res = _handle_screenshot_conn(boss, target_host, eff_req, caller_host=srv.bound_host)
            with suppress(OSError):
                conn.settimeout(SCREENSHOT_SEND_TIMEOUT_SECS)
            srv._send_json(conn, shot_res)
            return

        if op == 'close':
            ok, res = _run_on_main_thread(
                boss,
                lambda b: _op_close_prepare(b, target_host, eff_req, defer_managed_close=True),
                timeout=MAIN_THREAD_TIMEOUT_SECS,
            )
            if not ok:
                srv._send_json(conn, {'ok': False, 'error': str(res)})
                return
            if isinstance(res, dict) and '_close_kill_plan' in res:
                plan = res.pop('_close_kill_plan')
                ok_kill, err_kill = _execute_close_kill_plan(boss, plan)
                if ok_kill:
                    res['killed_session'] = plan.get('session') or ''
                elif err_kill:
                    res['kill_warning'] = err_kill
                wid_to_close = res.get('closed_window_id')
                if isinstance(wid_to_close, int) and not isinstance(wid_to_close, bool):
                    _run_on_main_thread(
                        boss,
                        lambda b, _wid=wid_to_close: _op_close_finish(b, _wid),
                        timeout=MAIN_THREAD_TIMEOUT_SECS,
                    )
            srv._send_json(conn, res if isinstance(res, dict) else {'ok': True, 'result': res})
            return

        ok, res = _run_on_main_thread(
            boss,
            lambda b: _handle_request_on_main(
                b,
                target_host,
                eff_req,
                wait_token=wait_token,
                caller_host=srv.bound_host,
            ),
            timeout=MAIN_THREAD_TIMEOUT_SECS,
        )
        if not ok:
            srv._send_json(conn, {'ok': False, 'error': str(res)})
            return

        if waiter is not None and isinstance(res, dict) and res.get('ok'):
            # E-6a: Release the active-connection slot BEFORE parking in --wait
            # so parked waiters never exhaust normal RPC capacity on this host.
            if conn_slot is not None and conn_slot[0]:
                conn_slot[0] = False
                srv._conn_sem.release()
            finished = waiter.event.wait(timeout=wait_timeout)
            res['waited'] = bool(finished)
            res['exit_code'] = waiter.exit_code if finished else None
            if not finished:
                res['ok'] = False
                res['error'] = 'wait timed out'

        srv._send_json(conn, res if isinstance(res, dict) else {'ok': True, 'result': res})
    except Exception as err:
        with suppress(OSError):
            srv._send_json(conn, {'ok': False, 'error': str(err)})
    finally:
        if wait_token:
            with _LOCK:
                _STORE.waiters.pop(wait_token, None)
        if waiter_slot_held:
            srv._waiter_sem.release()
        with suppress(OSError):
            conn.close()


def _rebind_live_servers() -> None:
    """Rebind preserved `_HostCtlServer` instances to the reloaded class so live accept loops run new handlers."""
    with _LOCK:
        for srv in list(_STORE.servers.values()):
            if type(srv) is not _HostCtlServer:
                with suppress(Exception):
                    srv.__class__ = _HostCtlServer
            if not hasattr(srv, '_conn_sem'):
                srv._conn_sem = threading.BoundedSemaphore(MAX_CONCURRENT_CONNS)
            if not hasattr(srv, '_waiter_sem'):
                srv._waiter_sem = threading.BoundedSemaphore(MAX_CONCURRENT_WAITERS)


_rebind_live_servers()


def ensure_host_server(boss: Any, host: str) -> str:
    """Ensure a local host-scoped ctl Unix socket is listening for `host`; return its path."""
    if boss is not None:
        _STORE.boss_ref[0] = boss
    mainthread.set_keepalive('ctl_server', True)
    h = (host or 'local').strip() or 'local'
    stale: _HostCtlServer | None = None
    with _LOCK:
        existing = _STORE.servers.get(h)
        if existing is not None:
            if os.path.exists(existing.sock_path):
                return existing.sock_path
            # Socket vanished from disk: stop old accept thread cleanly before replacing (P0-7)
            stale = _STORE.servers.pop(h, None)
    if stale is not None:
        stale.stop()

    path = local_ctl_sock_path(h)
    srv = _HostCtlServer(h, path)
    if srv.start():
        with _LOCK:
            _STORE.servers[h] = srv
        return path
    return ''


def sync_servers_for_boss(boss: Any) -> None:
    """Ensure local ctl servers exist for `local` and all currently open remote hosts."""
    if boss is None:
        return
    _STORE.boss_ref[0] = boss
    mainthread.set_keepalive('ctl_server', True)
    with suppress(Exception):
        registry.prune_dead_panes(boss)
    hosts: set[str] = {'local'}
    for tm in getattr(boss, 'all_tab_managers', ()) or ():
        for t in getattr(tm, 'tabs', ()) or ():
            for w in getattr(t, 'windows', ()) or ():
                if getattr(w, 'destroyed', False):
                    continue
                h = _window_host(w)
                if h and not ssh_util.is_local_host(h):
                    hosts.add(h)
    for h in hosts:
        ensure_host_server(boss, h)


def stop_all_servers() -> None:
    """Stop all ctl servers and unlink sockets cleanly on Kitty quit."""
    with _LOCK:
        items = list(_STORE.servers.values())
        _STORE.servers.clear()
        waiters = list(_STORE.waiters.values())
        _STORE.waiters.clear()
    for w in waiters:
        _complete_waiter(w, -1)
    for srv in items:
        srv.stop()
    mainthread.set_keepalive('ctl_server', False)


def active_timer_id() -> int | None:
    return mainthread.active_timer_id()


def reset_for_tests() -> None:
    stop_all_servers()
    with _LOCK:
        _STORE.boss_ref[0] = None
        _STORE.screenshot_switch_depth = 0
        _STORE.in_tab_overlays.clear()
        _STORE.in_tab_tab_state.clear()
        _STORE.recent_panel_callers.clear()


def send_local_signal_ex(
    kind: str,
    payload: str = '',
    timeout: float = 18.0,
) -> tuple[bool, dict[str, Any], str]:
    """Out-of-band authenticated helper signal returning `(ok, response_dict, error)`."""
    try:
        raw_wid = os.environ.get('KITTY_WINDOW_ID', '').strip()
        if not raw_wid.isdigit():
            return (False, {}, 'not running inside a Kitty window')
        kpid = os.environ.get('KITTY_PID', '').strip()
        if not kpid.isdigit():
            listen_on = os.environ.get('KITTY_LISTEN_ON', '')
            m = re.search(r'kitty-(\d+)$', listen_on)
            kpid = m.group(1) if m else ''
        if not kpid.isdigit():
            return (False, {}, 'cannot determine Kitty PID for local ctl socket')

        sock_path = local_ctl_sock_path('local', int(kpid))
        if not os.path.exists(sock_path):
            return (False, {}, f'local ctl socket not found ({sock_path})')

        req = {
            'op': 'signal',
            'window_id': int(raw_wid),
            'kind': kind,
            'payload': payload,
        }
        raw = (json.dumps(req, separators=(',', ':')) + '\n').encode('utf-8')
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(sock_path)
            s.sendall(raw)
            buf = b''
            while b'\n' not in buf and len(buf) < MAX_REQUEST_BYTES:
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
        if not buf:
            return (False, {}, 'empty response from Kitty ctl socket')
        resp = json.loads(buf.split(b'\n', 1)[0].decode('utf-8', errors='replace'))
        if isinstance(resp, dict) and resp.get('ok'):
            return (True, resp, '')
        err = str(resp.get('error') or 'signal rejected') if isinstance(resp, dict) else 'invalid reply'
        return (False, resp if isinstance(resp, dict) else {}, err)
    except Exception as err:
        return (False, {}, str(err))


def send_local_signal(kind: str, payload: str = '', timeout: float = 18.0) -> tuple[bool, str]:
    """Out-of-band authenticated helper signal to Kitty's local 0600 ctl socket (B1-3 / C-7)."""
    ok, _resp, err = send_local_signal_ex(kind, payload=payload, timeout=timeout)
    return (ok, err)
