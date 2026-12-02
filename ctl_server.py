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

from contextlib import suppress
import json
import math
import os
import re
import shlex
import socket
import subprocess
import sys
import threading
import time
import uuid
from typing import Any

from . import mainthread
from . import manifest
from . import mux as shpool_mux
from . import panel_proto
from . import paths
from . import registry
from . import remote_context
from . import ssh_util
from . import state as shpool_state
from . import telemetry
from . import ws_sync
from . import zmx

MAX_REQUEST_BYTES = 65536
MAIN_THREAD_TIMEOUT_SECS = 8.0
MAX_WAIT_TIMEOUT_SECS = 3600.0
MAX_CONCURRENT_CONNS = 32
_PID_MONITOR_FALLBACK_GRACE_SECS = 0.5
_MANIFEST_PERSISTED_VARS = frozenset(('remote_cwd', 'tab_name', 'pin_icon'))
_VALID_DIRECTIONS = frozenset(('left', 'right', 'up', 'down', 'vsplit', 'hsplit', ''))
_VALID_EDGES = frozenset(('top', 'bottom', 'left', 'right', ''))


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
        keys = [str(w.id)]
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
        if not include_ephemeral_panels and not strict_match:
            # An os-panel overlay stores its originating window id in `kmux_caller_wid`
            # so nested split/new_tab launches target the exact originating tab even if
            # the remote CLI did not forward `KMUX_CALLER_WID`.
            panel_rec = registry.find_pane_by_token(caller_token)
            panel_wid = panel_rec.get('window_id') if panel_rec else None
            panel_win = (getattr(boss, 'window_id_map', None) or {}).get(panel_wid) if panel_wid is not None else None
            if panel_win is not None:
                raw_orig = (getattr(panel_win, 'user_vars', None) or {}).get('kmux_caller_wid', '')
                if isinstance(raw_orig, str) and raw_orig.strip().isdigit():
                    orig_wid = int(raw_orig.strip())
                    for tm, t, w in candidates:
                        if getattr(w, 'id', None) == orig_wid:
                            return (tm, t, w)
        if strict_match:
            return None
    if caller_session:
        for tm, t, w in candidates:
            ident = registry.resolve_pane_identity(w) or {}
            if (ident.get('session') or '').strip() == caller_session:
                return (tm, t, w)
        if strict_match:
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
    dont_take_focus = bool(req.get('dont_take_focus'))
    in_pane = bool(req.get('in_pane'))
    wait_mode = bool(req.get('wait'))
    # Non-wait `split`/`new_tab` launches with a command stay zmx-backed so sibling
    # discovery (`kmux-ctl ls`), pane reuse, and restart persistence work automatically.
    ephemeral = bool(req.get('ephemeral')) or (op == 'overlay') or (wait_mode and bool(cmd_args))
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
        'cwd': cwd,
        'title': title,
        'dont_take_focus': dont_take_focus,
        'in_pane': in_pane,
        'ephemeral': ephemeral,
    }, '')


def _parse_caller_wid(req: dict[str, Any]) -> int | None:
    raw = req.get('caller_wid')
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return None


# --- Per-op main-thread handlers ---

def _op_ping(boss: Any, bound_host: str) -> dict[str, Any]:
    wins = _find_host_windows(boss, bound_host)
    sessions: list[str] = []
    for _tm, _t, w in wins:
        sn = shpool_state.window_session_name(w)
        if sn and sn not in sessions:
            sessions.append(sn)
    return {
        'ok': True,
        'host': bound_host,
        'kitty_pid': os.getpid(),
        'windows': len(wins),
        'sessions': sessions,
    }


def _op_signal(boss: Any, bound_host: str, req: dict[str, Any]) -> dict[str, Any]:
    if bound_host != 'local':
        return {'ok': False, 'error': 'signal op is only accepted on the local ctl socket'}
    from . import plugins as mux_plugins
    from . import zmx

    raw_wid = req.get('window_id')
    if isinstance(raw_wid, bool) or not isinstance(raw_wid, int):
        return {'ok': False, 'error': 'missing or invalid window_id'}
    w = (getattr(boss, 'window_id_map', None) or {}).get(raw_wid)
    if w is None or getattr(w, 'destroyed', False):
        return {'ok': False, 'error': f'window {raw_wid} not found'}
    kind = str(req.get('kind') or '').strip().lower()
    payload = str(req.get('payload') or '').strip()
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
        argv = ssh_util.ssh_argv(
            host,
            remote_cmd,
            stdin_null=True,
            disable_tty=True,
            batch_mode=True,
            connect_timeout=4,
        )
        res = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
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


def _is_window_notify_suppressed_fallback(window: Any, tab: Any = None) -> bool:
    if window is None or getattr(window, 'destroyed', False):
        return False
    uv = getattr(window, 'user_vars', None) or {}
    if (
        (uv.get('notify_suppress') or '').strip() == '1'
        or (uv.get('notify_priority') or '').strip().lower() == 'none'
    ):
        return True
    t = tab
    if t is None:
        tabref = getattr(window, 'tabref', None)
        if callable(tabref):
            with suppress(Exception):
                t = tabref()
    if t is not None:
        for w in getattr(t, 'windows', ()) or ():
            if getattr(w, 'destroyed', False):
                continue
            uv_w = getattr(w, 'user_vars', None) or {}
            if (uv_w.get('notify_suppress') or '').strip() == '1':
                return True
    return False


def _fallback_handle_user_var_change(boss: Any, tab: Any, w: Any, key: str, val: str) -> None:
    """Pure-Python fallback for `_op_set_var` when Kitty's `watcher` module is unavailable (e.g. System Python 3.9)."""
    uv = getattr(w, 'user_vars', None)
    if key == 'agent_status':
        status = val.strip()
        if status in ('done', 'needs_input', 'error'):
            if telemetry.is_window_in_shpool_attach_grace(w):
                telemetry.clear_notification(w.id)
                if getattr(w, 'needs_attention', False):
                    with suppress(Exception):
                        w.needs_attention = False
                if status in ('done', 'error') and isinstance(uv, dict):
                    uv['agent_status'] = 'idle'
            elif not getattr(w, 'is_focused', False):
                if not _is_window_notify_suppressed_fallback(w, tab):
                    ctx = telemetry.detect_remote_context(w)
                    label = f"{ctx['host']}:{ctx['session']}" if ctx['host'] and ctx['session'] else (ctx['host'] or 'local')
                    msg = {'needs_input': 'Needs input', 'error': 'Error'}.get(status, 'Done')
                    telemetry.record_notification(w.id, f'{msg} ({label})', '', kind=status)
            elif status in ('done', 'error'):
                if isinstance(uv, dict):
                    uv['agent_status'] = 'idle'
                telemetry.clear_notification(w.id)
                if getattr(w, 'needs_attention', False):
                    with suppress(Exception):
                        w.needs_attention = False
        elif status in ('', 'idle', 'running'):
            telemetry.clear_notification(w.id)
            if getattr(w, 'needs_attention', False):
                with suppress(Exception):
                    w.needs_attention = False
    elif key == 'notify_msg':
        text = val.strip()
        if text:
            if (
                not getattr(w, 'is_focused', False)
                and not telemetry.is_window_in_shpool_attach_grace(w)
                and not _is_window_notify_suppressed_fallback(w, tab)
            ):
                telemetry.record_notification(w.id, text, '', kind='user_var')
        else:
            telemetry.clear_notification(w.id)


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


def _can_use_os_panel() -> bool:
    """Return True iff Kitty's in-process ``--type=os-panel`` layer-shell is live and supported."""
    try:
        from kitty.fast_data_types import get_boss, is_layer_shell_supported
        if get_boss() is None:
            return False
        return bool(is_layer_shell_supported())
    except Exception:
        return False


def _compute_overlay_panel_size(os_wid: int | None, req: dict[str, Any]) -> tuple[int, int]:
    """Return ``(columns, lines)`` sized proportionally to the originating Kitty OS window."""
    req_cols = req.get('columns')
    req_lines = req.get('lines')
    win_cols = 150
    win_rows = 46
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
                win_cols = max(60, int(w_raw / cw))
            if h_raw > 0 and ch > 0:
                win_rows = max(20, int(h_raw / ch))
    cols = max(84, min(160, int(round(win_cols * 0.80))))
    lines = max(24, min(72, int(round(win_rows * 0.75))))
    if isinstance(req_cols, int) and not isinstance(req_cols, bool):
        cols = max(40, min(220, req_cols))
    if isinstance(req_lines, int) and not isinstance(req_lines, bool):
        lines = max(10, min(80, req_lines))
    return (cols, lines)


def _build_overlay_panel_launch_args(
    boss: Any,
    orig_win: Any,
    os_wid: int | None,
    req: dict[str, Any],
) -> list[str]:
    cols, lines = _compute_overlay_panel_size(os_wid, req)
    placed_os_wid, placement = panel_proto.compute_centered_panel_placement(
        boss, cols, lines, window=orig_win
    )
    return_os_wid = placed_os_wid if placed_os_wid is not None else os_wid
    edge = str(placement.get('edge') or 'center-sized')
    args: list[str] = [
        '--type=os-panel',
        '--os-panel', f'edge={edge}',
        '--os-panel', 'layer=overlay',
        '--os-panel', 'focus-policy=exclusive',
        '--os-panel', f'lines={lines}',
        '--os-panel', f'columns={cols}',
        '--var=hide_tab_bar=1',
        '--var=kmux_ephemeral_panel=1',
        '--var=kmux_aux_pane=1',
    ]
    if return_os_wid is not None:
        args.append(f'--var=kmux_return_os_wid={int(return_os_wid)}')
    if getattr(orig_win, 'id', None) is not None:
        args.append(f'--var=kmux_caller_wid={int(orig_win.id)}')
    if edge == 'none':
        args.extend([
            '--os-panel', f"margin-left={int(placement.get('margin_left', 0))}",
            '--os-panel', f"margin-top={int(placement.get('margin_top', 0))}",
            '--os-panel', 'margin-right=0',
            '--os-panel', 'margin-bottom=0',
        ])
        out_name = str(placement.get('output_name') or '').strip()
        if out_name:
            args.extend(['--os-panel', f'output-name={out_name}'])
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


def _op_launch(boss: Any, bound_host: str, op: str, req: dict[str, Any], wait_token: str = '') -> dict[str, Any]:
    validated, err = _validate_launch_request(op, req)
    if validated is None:
        return {'ok': False, 'error': err}

    caller_token = str(req.get('caller_token') or '').strip()
    caller_wid = _parse_caller_wid(req)
    caller_sess = str(req.get('caller_session') or req.get('session') or '').strip()
    caller_ws_id = str(req.get('caller_ws_id') or req.get('ws_id') or '').strip()
    ctx = _find_caller_context(
        boss,
        bound_host,
        caller_token=caller_token,
        caller_wid=caller_wid,
        caller_session=caller_sess,
        caller_ws_id=caller_ws_id,
        allow_fallback=True,
        allow_ws_id_fallback=True,
    )
    if ctx is None:
        return {'ok': False, 'error': f'no open Kitty window for host {bound_host}'}
    tm, tab, orig_win = ctx

    cwd = validated['cwd']
    title = validated['title']
    cmd_args = validated['cmd_args']
    env_map = validated['env_map']
    direction = validated['direction'] or 'down'
    edge = validated['edge']
    bias = validated['bias']
    dont_take_focus = validated['dont_take_focus']
    in_pane = validated['in_pane']
    ephemeral = validated['ephemeral']

    os_wid = getattr(tm, 'os_window_id', None)
    ws_meta = shpool_state.get_workspace_for_window(orig_win)
    tab_session = shpool_state.tab_session_name(tab)
    prev_tab = getattr(tm, 'active_tab', None)
    prev_tab_active_win = getattr(tab, 'active_window', None)

    launch_args: list[str] = []
    use_os_panel = False
    if op == 'overlay':
        if not in_pane and not dont_take_focus and _can_use_os_panel():
            use_os_panel = True
            launch_args.extend(_build_overlay_panel_launch_args(boss, orig_win, os_wid, req))
        else:
            launch_args.append('--type=overlay')
            launch_args.append('--var=kmux_aux_pane=1')
            if getattr(orig_win, 'id', None) is not None:
                launch_args.append(f'--next-to=id:{orig_win.id}')
    elif op == 'new_tab':
        launch_args.append('--type=tab')
        if getattr(orig_win, 'id', None) is not None:
            launch_args.append(f'--next-to=id:{orig_win.id}')
    else:
        axis = 'vsplit' if direction in ('left', 'right', 'vsplit') else 'hsplit'
        launch_args.append(f'--location={axis}')
        if getattr(orig_win, 'id', None) is not None:
            launch_args.append(f'--next-to=id:{orig_win.id}')
        if bias is not None:
            launch_args.append(f'--bias={bias:g}')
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
        if cmd_args or env_map:
            managed_exec_cmd = _build_managed_exec_cmd(cmd_args, env_map)
        launch_args = manifest.build_managed_pane_launch_args(
            ws_meta['host'],
            new_sess_name,
            cwd=cwd,
            ws_id=ws_meta['ws_id'],
            ws_name=ws_meta.get('ws_name') or ws_meta['ws_id'],
            client_id=ws_meta.get('client_id') or '',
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

    new_win = _invoke_kitty_launch(
        boss,
        launch_args,
        op=op,
        target_tab=tab,
        orig_win=orig_win,
        use_os_panel=use_os_panel,
        child_death_callback=child_death_cb,
    )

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
                ws_id=(ws_meta['ws_id'] if (ws_meta and op in ('new_tab', 'split')) else ''),
                ws_name=((ws_meta.get('ws_name') or ws_meta['ws_id']) if (ws_meta and op in ('new_tab', 'split')) else ''),
                is_placeholder=False,
                ctl_host=bound_host,
                wait_token=wait_token,
                pane_token=pane_token,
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
                    telemetry.apply_tab_bar_visibility_for_tm(panel_tm, True)
            with suppress(Exception):
                telemetry.sync_all_tab_bars(boss)
        if op == 'new_tab' and title:
            with suppress(Exception):
                tref = getattr(new_win, 'tabref', None)
                new_tab = tref() if callable(tref) else getattr(tm, 'active_tab', None)
                if new_tab is not None and new_tab is not tab:
                    new_tab.set_title(title)

    if op == 'split' and new_win is not None:
        if edge in ('top', 'bottom', 'left', 'right') or direction in ('left', 'up'):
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
        if dont_take_focus:
            restore_win = prev_tab_active_win if (
                prev_tab_active_win is not None and not getattr(prev_tab_active_win, 'destroyed', False)
            ) else orig_win
            with suppress(Exception):
                tab.set_active_window(restore_win)
    elif op == 'overlay' and dont_take_focus and prev_tab_active_win is not None:
        if not getattr(prev_tab_active_win, 'destroyed', False):
            with suppress(Exception):
                tab.set_active_window(prev_tab_active_win)

    if dont_take_focus:
        if prev_tab is not None and getattr(tm, 'active_tab', None) is not prev_tab:
            with suppress(Exception):
                tm.set_active_tab(prev_tab)
    elif op in ('split', 'overlay'):
        # Focus-taking split/overlay from a background tab activates that tab (D-4)
        if getattr(tm, 'active_tab', None) is not tab:
            with suppress(Exception):
                tm.set_active_tab(tab)
        if os_wid is not None and op == 'split':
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

    if not ephemeral and ws_meta and os_wid is not None and new_win is not None:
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


def _handle_request_on_main(boss: Any, bound_host: str, req: dict[str, Any], wait_token: str = '') -> dict[str, Any]:
    op = str(req.get('op') or '').strip().lower()
    if op == 'ping':
        return _op_ping(boss, bound_host)
    if op == 'signal':
        return _op_signal(boss, bound_host, req)
    if op == 'focus':
        return _op_focus(boss, bound_host, req)
    if op == 'close':
        return _op_close(boss, bound_host, req)
    if op == 'set_var':
        return _op_set_var(boss, bound_host, req)
    if op in ('new_tab', 'split', 'overlay'):
        return _op_launch(boss, bound_host, op, req, wait_token=wait_token)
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

        op = str(req.get('op') or '').strip().lower()
        want_wait = bool(req.get('wait')) and op in ('new_tab', 'split', 'overlay')
        wait_timeout = MAX_WAIT_TIMEOUT_SECS
        if want_wait:
            raw_wt = req.get('wait_timeout', MAX_WAIT_TIMEOUT_SECS)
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

        boss = _STORE.boss_ref[0]
        if boss is None:
            srv._send_json(conn, {'ok': False, 'error': 'Kitty boss not ready'})
            return

        if op == 'close':
            ok, res = _run_on_main_thread(
                boss,
                lambda b: _op_close_prepare(b, srv.bound_host, req, defer_managed_close=True),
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
            lambda b: _handle_request_on_main(b, srv.bound_host, req, wait_token=wait_token),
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


def send_local_signal(kind: str, payload: str = '', timeout: float = 18.0) -> tuple[bool, str]:
    """Out-of-band authenticated helper signal to Kitty's local 0600 ctl socket (B1-3 / C-7)."""
    try:
        raw_wid = os.environ.get('KITTY_WINDOW_ID', '').strip()
        if not raw_wid.isdigit():
            return (False, 'not running inside a Kitty window')
        kpid = os.environ.get('KITTY_PID', '').strip()
        if not kpid.isdigit():
            listen_on = os.environ.get('KITTY_LISTEN_ON', '')
            m = re.search(r'kitty-(\d+)$', listen_on)
            kpid = m.group(1) if m else ''
        if not kpid.isdigit():
            return (False, 'cannot determine Kitty PID for local ctl socket')

        sock_path = local_ctl_sock_path('local', int(kpid))
        if not os.path.exists(sock_path):
            return (False, f'local ctl socket not found ({sock_path})')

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
            return (False, 'empty response from Kitty ctl socket')
        resp = json.loads(buf.split(b'\n', 1)[0].decode('utf-8', errors='replace'))
        if isinstance(resp, dict) and resp.get('ok'):
            return (True, '')
        return (False, str(resp.get('error') or 'signal rejected') if isinstance(resp, dict) else 'invalid reply')
    except Exception as err:
        return (False, str(err))
