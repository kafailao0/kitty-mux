"""Unified Kitty global watcher for kitty-mux.

Coordinates:
  - Window-level local/remote shpool workspaces (layout saves, takeover/reattach, auto-reattach)
  - Async telemetry, OSC 7501 program_status badges/notifications, OSC 99 mirroring & tab-bar auto-hide
  - Native OSC 7 CWD tracking (`on_cwd_change`)
  - Session autosave & restored-prompt command prefill
  - OSC 1337 SetUserVar=open_url remote HTTP(S) URL opener
  - External `~/.config/kitty/kitty_mux.d/*.py` plugin lifecycle hooks
"""

from __future__ import annotations

from contextlib import suppress
import atexit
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

from kitty.boss import Boss
from kitty.constants import config_dir
from kitty.fast_data_types import add_timer
from kitty.notifications import OnlyWhen
from kitty.utils import log_error
from kitty.window import Window

_PKG_PARENT = (
    os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    if '__file__' in globals()
    else config_dir
)
if _PKG_PARENT not in sys.path:
    sys.path.insert(0, _PKG_PARENT)

from kitty_mux import actions_workspace
from kitty_mux import config as mux_config
from kitty_mux import ctl_server
from kitty_mux import mainthread
from kitty_mux import mux as shpool_mux
from kitty_mux import open_url as mux_open_url
from kitty_mux import panel_proto
from kitty_mux import paths
from kitty_mux import plugins as mux_plugins
from kitty_mux import registry
from kitty_mux import remote_context
from kitty_mux import session_prefill as mux_session_prefill
from kitty_mux import ssh_util
from kitty_mux import theme as mux_theme
from kitty_mux import state as shpool_state
from kitty_mux import tab_model
from kitty_mux import telemetry
from kitty_mux import tunnels as mux_tunnels
from kitty_mux import var_schema
from kitty_mux import ws_sync
from kitty_mux import zmx

_REFRESH_INTERVAL_SECONDS = 2.0
_FALLBACK_OWNER_POLL_STALE_SECONDS = 10.0
_WAKE_SLEEP_GAP_SECONDS = 5.0
_POST_WAKE_WATCH_SECONDS = 90.0
_POST_WAKE_REDRAW_DELAY_SECONDS = 1.5
_ALT_SCREEN_BOUNCE_DELAY_SECONDS = 0.08
_ALT_SCREEN_BOUNCE_COOLDOWN_SECONDS = 1.5

# Kernel TTY injection messages (e.g. macOS/BSD NFS client tprintf()) that write
# directly to a process's controlling PTY and corrupt full-screen alt-screen TUIs.
_KERNEL_TTY_NOISE_RE = re.compile(
    r'\bnfs server [^\s:]+(?::[^\s:]*)?:\s*(?:lockd\s+)?(?:not responding|is alive again)\b',
    re.IGNORECASE,
)

_TIMER_STARTED = bool(globals().get('_TIMER_STARTED', False))
_LAST_SEEN_TELEMETRY_VERSION = int(globals().get('_LAST_SEEN_TELEMETRY_VERSION', -1))
_LAST_SEEN_PLUGIN_DIRTY_VERSION = int(globals().get('_LAST_SEEN_PLUGIN_DIRTY_VERSION', -1))
_FALLBACK_POLL_INFLIGHT: set[str] = set()
_RECOVERY_BACKOFF: dict[str, float] = {}
_LAST_TICK_WALL: float = 0.0
_LAST_TICK_MONO: float = 0.0
_POST_WAKE_UNTIL: float = 0.0
_ALT_SCREEN_NOISE_STATE: dict[int, dict[str, Any]] = {}
_ALT_SCREEN_BOUNCE_INFLIGHT: set[int] = set()
_LAST_PROGRAM_STATUS: dict[int, tuple[str, str, str]] = {}
_LAST_REPORTED_CWD: dict[int, str] = {}
_PROG_NOTIF_ID_PREFIX = 'kmux-prog-'


def _sync_last_program_status(window: Any) -> None:
    """Recompute `_LAST_PROGRAM_STATUS[window.id]` from the window's remaining OSC 7501 records."""
    wid = getattr(window, 'id', None)
    if wid is None:
        return
    rem = tab_model.extract_program_status_record(window)
    rem_status = tab_model.program_status_to_agent_status([rem] if rem else [])
    if rem_status and rem is not None:
        _LAST_PROGRAM_STATUS[wid] = (rem_status, rem.get('kind') or '', rem.get('msg') or '')
    else:
        _LAST_PROGRAM_STATUS.pop(wid, None)


def _seed_program_status_cache(boss: Any) -> None:
    """Seed `_LAST_PROGRAM_STATUS` for live windows (e.g. after reload_config)."""
    if boss is None:
        return
    for w in list(getattr(boss, 'all_windows', ()) or ()):
        if getattr(w, 'destroyed', False):
            continue
        wid = getattr(w, 'id', None)
        if wid is None or wid in _LAST_PROGRAM_STATUS:
            continue
        _sync_last_program_status(w)


def _mark_all_tab_bars_dirty(boss: Boss) -> None:
    for tm in boss.all_tab_managers:
        with suppress(Exception):
            tm.mark_tab_bar_dirty()


def _os_window_id_for_window(window: Any) -> int | None:
    os_wid = getattr(window, 'os_window_id', None)
    if os_wid is not None:
        return os_wid
    tabref = getattr(window, 'tabref', None)
    if callable(tabref):
        with suppress(Exception):
            tab = tabref()
            if tab is not None:
                tm = tab.tab_manager_ref()
                if tm is not None:
                    return getattr(tm, 'os_window_id', None)
    return None


def _active_remote_hosts(boss: Boss) -> set[str]:
    hosts: set[str] = set()
    for window in boss.all_windows:
        ctx = telemetry.detect_remote_context(window)
        if ctx['host'] and not telemetry.is_local_host(ctx['host']):
            hosts.add(ctx['host'])
    for meta in shpool_state.all_workspaces().values():
        h = meta.get('host')
        if h and not telemetry.is_local_host(h):
            hosts.add(h)
    return hosts


def _in_shpool_attach_grace(window: Any) -> bool:
    return bool(telemetry.is_window_in_shpool_attach_grace(window))


def _is_internal_notification(cmd: Any) -> bool:
    if cmd is None:
        return False
    if bool(getattr(cmd, '_kmux_internal', False)):
        return True
    ident = str(getattr(cmd, 'identifier', '') or '')
    return ident.startswith(mux_plugins.INTERNAL_NOTIFICATION_ID_PREFIX)


def _set_window_user_var_safe(window: Any, key: str, val: str, *, direct: bool = False) -> None:
    if not direct and hasattr(window, 'set_user_var'):
        with suppress(Exception):
            window.set_user_var(key, val)
            return
    uv = getattr(window, 'user_vars', None)
    if isinstance(uv, dict):
        if val:
            uv[key] = val
        else:
            uv.pop(key, None)


def _clear_window_stale_alerts(boss: Boss, window: Window) -> bool:
    changed = telemetry.clear_notification(window.id)
    if getattr(window, 'needs_attention', False):
        with suppress(Exception):
            window.needs_attention = False
            tabref = getattr(window, 'tabref', None)
            tab = tabref() if callable(tabref) else None
            if tab is not None:
                tab.relayout_borders()
            changed = True
    nm = getattr(boss, 'notification_manager', None)
    if nm is not None:
        in_prog = getattr(nm, 'in_progress_notification_commands', None)
        if in_prog:
            for nid, cmd in list(in_prog.items()):
                if getattr(cmd, 'channel_id', None) == window.id and not _is_internal_notification(cmd):
                    with suppress(Exception):
                        nm.close_notification(nid)
                    with suppress(Exception):
                        nm.purge_notification(cmd)
                    changed = True
    return changed


def _is_window_notify_suppressed(window: Any) -> bool:
    """Return True if `window` or any sibling pane in its tab has `notify_suppress=1`."""
    if window is None or getattr(window, 'destroyed', False):
        return False
    uv = getattr(window, 'user_vars', None) or {}
    if (
        (uv.get('notify_suppress') or '').strip() == '1'
        or (
            (uv.get('notify_priority') or '').strip().lower() == 'none'
            and (uv.get('notify_always') or '').strip() != '1'
        )
    ):
        return True
    tabref = getattr(window, 'tabref', None)
    tab = tabref() if callable(tabref) else None
    if tab is not None:
        for w in getattr(tab, 'windows', ()):
            if getattr(w, 'destroyed', False):
                continue
            uv_w = getattr(w, 'user_vars', None) or {}
            if (uv_w.get('notify_suppress') or '').strip() == '1':
                return True
    return False


def _hook_notification_manager(boss: Boss, *, force: bool = False) -> None:
    nm = getattr(boss, 'notification_manager', None)
    if nm is None or (not force and getattr(nm, '_kitty_mux_notify_hook_rev', 0) >= 6):
        return
    orig = getattr(nm, '_kitty_mux_orig_notify_with_command', None) or nm.notify_with_command
    nm._kitty_mux_orig_notify_with_command = orig

    def _wrapped(cmd: Any, channel_id: int, *args: Any, **kwargs: Any) -> Any:
        # P1-4: Internal mux_plugins.notify / actions_common.notify toasts pass straight
        # through to macOS/OS notifications and NEVER leak into _NOTIFICATIONS.
        if _is_internal_notification(cmd):
            return orig(cmd, channel_id, *args, **kwargs)
        win = boss.window_id_map.get(channel_id)
        in_grace = bool(win is not None and _in_shpool_attach_grace(win))
        suppressed = bool(win is not None and _is_window_notify_suppressed(win))
        if (
            win is not None
            and (in_grace or suppressed)
            and getattr(cmd, 'only_when', None) != OnlyWhen.always
        ):
            return None
        res = orig(cmd, channel_id, *args, **kwargs)
        # Program-status desktop notifications emitted by `on_program_status_change`
        # already recorded their telemetry entry; pass through without overwriting as osc99.
        if getattr(cmd, '_kmux_program_status', False):
            return res
        if res is not None:
            with suppress(Exception):
                if (
                    win is not None
                    and not getattr(win, 'is_focused', False)
                    and not in_grace
                    and not suppressed
                ):
                    # F-5: Use shared effective_agent_status (respects SESS_IDLE on remote panes).
                    agent_st = telemetry.effective_agent_status(win)
                    if agent_st != 'running':
                        title = getattr(cmd, 'title', '') or 'Notification'
                        body = getattr(cmd, 'body', '') or ''
                        telemetry.record_notification(channel_id, title, body, kind='osc99')
                        _mark_all_tab_bars_dirty(boss)
        return res

    nm.notify_with_command = _wrapped
    nm._kitty_mux_notify_hook_rev = 6


def _sync_local_agent_states(boss: Boss) -> bool:
    changed = False
    for window in boss.all_windows:
        raw_st = tab_model.program_status_to_agent_status(window)
        # F-5: Use shared effective_agent_status so dead remote agents don't clear bells forever.
        st = telemetry.effective_agent_status(window)
        if raw_st in ('running', 'idle', 'done', 'error', 'needs_input') and st == '':
            # Telemetry confirmed remote/local agent exited -> clear stale OSC 7501 state.
            telemetry.clear_window_program_status(window)
            wid = getattr(window, 'id', None)
            if wid is not None:
                _LAST_PROGRAM_STATUS.pop(wid, None)
            changed = True
            cur_n = telemetry.get_notification(window.id)
            if cur_n is not None and cur_n.get('kind') in ('done', 'error', 'needs_input'):
                telemetry.clear_notification(window.id)
        elif raw_st in ('done', 'error') and getattr(window, 'is_focused', False):
            # Clear focused 'done' AND 'error' consistently.
            if telemetry.clear_window_program_status(window, unseen_only=True):
                _sync_last_program_status(window)
                changed = True
        elif _in_shpool_attach_grace(window):
            if getattr(window, 'needs_attention', False) or telemetry.get_notification(window.id) is not None:
                if _clear_window_stale_alerts(boss, window):
                    changed = True
            if raw_st in ('done', 'error'):
                if telemetry.clear_window_program_status(window, unseen_only=True):
                    _sync_last_program_status(window)
                    changed = True
        elif st == 'running' and (
            getattr(window, 'needs_attention', False)
            or telemetry.get_notification(window.id) is not None
        ):
            if _clear_window_stale_alerts(boss, window):
                changed = True
    return changed


# --- Workspace persistence & takeover ---

def schedule_workspace_save(
    boss: Boss,
    os_wid: int | None,
    session_name: str | None = None,
) -> None:
    if os_wid is None or not mux_config.feature_enabled('workspaces', True):
        return
    ws_sync.schedule_save(boss, os_wid, session_name=session_name)


def _fallback_poll_host_owners(host: str) -> None:
    if host in _FALLBACK_POLL_INFLIGHT:
        return
    _FALLBACK_POLL_INFLIGHT.add(host)

    def _worker() -> None:
        try:
            if not shpool_state.is_host_connected(host):
                return
            rows, err = shpool_mux.list_workspaces(host, mux_only=True)
            if err is None and isinstance(rows, list):
                owners = {
                    r['id']: {
                        'owner_client_id': r.get('owner_client_id', ''),
                        'owner_host': r.get('owner_host', ''),
                        'name': r.get('name', ''),
                        'generation': r.get('generation', 0),
                    }
                    for r in rows
                    if r.get('id')
                }
                shpool_state.feed_ws_owners(host, owners)
        finally:
            _FALLBACK_POLL_INFLIGHT.discard(host)

    threading.Thread(target=_worker, name=f'kitty-mux-ws-owners-{host}', daemon=True).start()


def _reclaim_recovered_workspaces(boss: Boss, host: str) -> None:
    """Resolve true manifest membership for unregistered panes on ``host`` and re-claim cleanly (P0-4 / D-6)."""
    now = time.monotonic()
    if now < _RECOVERY_BACKOFF.get(host, 0.0) or not registry.mark_host_recovering(host):
        return
    cid, ohost = shpool_mux.get_client_identity()

    def _worker() -> tuple[bool, dict[str, dict[str, Any]], str]:
        return shpool_mux.resolve_host_memberships(host, timeout=5.0)

    def _on_done(res: Any, exc: BaseException | None) -> None:
        try:
            _handle_memberships(res, exc)
        finally:
            # Clear only AFTER mark_attaching() has been acquired for every workspace
            # to register so ws_sync cannot race between membership resolution and claim.
            registry.clear_host_recovering(host)

    def _handle_memberships(res: Any, exc: BaseException | None) -> None:
        if exc is not None or not isinstance(res, tuple):
            _RECOVERY_BACKOFF[host] = time.monotonic() + 15.0
            return
        ok, memberships, _err = res
        if not ok or not isinstance(memberships, dict):
            _RECOVERY_BACKOFF[host] = time.monotonic() + 15.0
            return
        _RECOVERY_BACKOFF[host] = time.monotonic() + 10.0

        # Group unregistered live windows on `host` by their TRUE manifest ws_id (not stale launch --ws-id)
        to_register: dict[tuple[int, str], dict[str, Any]] = {}
        rekeyed_any = False
        for os_wid, tm in list((getattr(boss, 'os_window_map', None) or {}).items()):
            for t in getattr(tm, 'tabs', ()):
                for w in getattr(t, 'windows', ()):
                    if getattr(w, 'destroyed', False):
                        continue
                    ident = registry.resolve_pane_identity(w)
                    if not ident or ident.get('host') != host:
                        continue
                    sess = (ident.get('session') or '').strip()
                    if not sess:
                        continue
                    m_info = memberships.get(sess)
                    if not isinstance(m_info, dict):
                        continue
                    real_ws_id = (m_info.get('ws_id') or '').strip()
                    if not real_ws_id:
                        continue
                    existing_loc = shpool_state.find_workspace(host, real_ws_id)
                    if existing_loc is not None:
                        # E-5d: Pane moved from a deleted workspace into an already-registered
                        # workspace — re-key pane identity so we don't keep polling every 10 s.
                        reg_ow, reg_sname = existing_loc
                        cur_ws_id = (ident.get('ws_id') or '').strip()
                        cur_sname = shpool_state.window_session_name(w)
                        if cur_ws_id != real_ws_id or cur_sname != reg_sname:
                            reg_meta = shpool_state.get_os_window_workspace(reg_ow, session_name=reg_sname) or {}
                            registry.transfer_panes_workspace(
                                [w],
                                dst_host=host,
                                dst_ws_id=real_ws_id,
                                dst_ws_name=str(reg_meta.get('ws_name') or m_info.get('ws_name') or real_ws_id),
                                dst_session_name=reg_sname,
                                tab=t,
                            )
                            rekeyed_any = True
                        continue
                    entry = to_register.setdefault(
                        (os_wid, real_ws_id),
                        {
                            'info': m_info,
                            'windows': [],
                            'tabs': [],
                            'max_seq': 1,
                        },
                    )
                    entry['windows'].append(w)
                    if t not in entry['tabs']:
                        entry['tabs'].append(t)
                    parsed = zmx.parse_pty_name(sess)
                    if parsed is not None and parsed[0] == real_ws_id:
                        entry['max_seq'] = max(entry['max_seq'], parsed[1])

        if rekeyed_any:
            _mark_all_tab_bars_dirty(boss)

        for (os_wid, ws_id), grp in to_register.items():
            info = grp['info']
            ws_name = str(info.get('ws_name') or ws_id)
            sname = shpool_state.make_kitty_session_name(host, ws_id)
            if not registry.mark_attaching(host, ws_id):
                continue

            def _claim_worker(h: str = host, wid: str = ws_id) -> tuple[dict[str, Any] | None, str | None]:
                return shpool_mux.claim_workspace(
                    h, wid, client_id=cid, owner_host=ohost, timeout=6.0, allow_wake=False
                )

            def _on_claimed(
                cres: Any,
                cexc: BaseException | None,
                ow: int = os_wid,
                wid: str = ws_id,
                sn: str = sname,
                wname: str = ws_name,
                wins: list[Any] = grp['windows'],
                tabs: list[Any] = grp['tabs'],
                mseq: int = grp['max_seq'],
            ) -> None:
                try:
                    if cexc is not None or not isinstance(cres, tuple):
                        return
                    ws_data, _cerr = cres
                    if ws_data is None:
                        return
                    if shpool_state.find_workspace(host, wid) is not None:
                        return
                    # E-5d: verify target OS window still exists and still contains live panes.
                    cur_tm = (getattr(boss, 'os_window_map', None) or {}).get(ow)
                    if cur_tm is None:
                        return
                    cur_tabs = list(getattr(cur_tm, 'tabs', ()))
                    cur_tab_wins = {
                        w for t in cur_tabs for w in getattr(t, 'windows', ())
                        if not getattr(w, 'destroyed', False)
                    }
                    live_wins = [w for w in wins if not getattr(w, 'destroyed', False) and w in cur_tab_wins]
                    if not live_wins:
                        return
                    for t in cur_tabs:
                        t_wins = [w for w in live_wins if w in getattr(t, 'windows', ())]
                        if t_wins:
                            registry.transfer_panes_workspace(
                                t_wins,
                                dst_host=host,
                                dst_ws_id=wid,
                                dst_ws_name=ws_data.get('name') or wname,
                                dst_session_name=sn,
                                tab=t,
                            )
                    shpool_state.register_os_window_workspace(
                        ow,
                        host=host,
                        ws_id=wid,
                        ws_name=ws_data.get('name') or wname,
                        client_id=cid,
                        owner_host=ohost,
                        generation=int(ws_data.get('generation') or 1),
                        next_pane_seq=max(mseq + 1, int(ws_data.get('next_pane_seq') or 2)),
                        rev=int(ws_data.get('rev') or 0),
                        detached=False,
                        session_name=sn,
                    )
                    ws_sync.clear_pending_reattach(host, wid, persist=True)
                    with suppress(Exception):
                        shpool_state.sync_tab_bar_filter(boss)
                    _mark_all_tab_bars_dirty(boss)
                finally:
                    registry.clear_attaching(host, wid)

            mainthread.run_async(_claim_worker, _on_claimed, name=f'kitty-mux-recover-{ws_id}')

    try:
        mainthread.run_async(_worker, _on_done, name=f'kitty-mux-memberships-{host}')
    except Exception:
        registry.clear_host_recovering(host)
        raise


def _recover_unregistered_workspaces(boss: Boss) -> bool:
    """Re-key moved workspaces across OS windows, and trigger manifest-backed recovery for unregistered panes."""
    recovered = False
    unregistered_hosts: set[str] = set()
    for os_wid, tm in list((getattr(boss, 'os_window_map', None) or {}).items()):
        groups: dict[tuple[str, str], list[Any]] = {}
        for t in getattr(tm, 'tabs', ()):
            for w in getattr(t, 'windows', ()):
                if getattr(w, 'destroyed', False):
                    continue
                ident = registry.resolve_pane_identity(w)
                if not ident:
                    continue
                h = (ident.get('host') or '').strip()
                wid = (ident.get('ws_id') or '').strip()
                if not (h and wid):
                    continue
                groups.setdefault((h, wid), []).append(w)

        for (found_host, found_ws_id), wins in groups.items():
            sname = shpool_state.make_kitty_session_name(found_host, found_ws_id)
            existing = shpool_state.find_workspace(found_host, found_ws_id)
            if existing is not None:
                old_os_wid, old_sname = existing
                if old_os_wid == os_wid:
                    continue
                # If all panes of this workspace moved out of old_os_wid (e.g. native tab drag),
                # re-key the workspace registration cleanly to os_wid (C-6).
                old_tm = boss.os_window_map.get(old_os_wid)
                old_has_panes = False
                if old_tm is not None:
                    for ot in getattr(old_tm, 'tabs', ()):
                        for ow in getattr(ot, 'windows', ()):
                            if getattr(ow, 'destroyed', False):
                                continue
                            oi = registry.resolve_pane_identity(ow)
                            if oi and oi.get('host') == found_host and oi.get('ws_id') == found_ws_id:
                                old_has_panes = True
                                break
                        if old_has_panes:
                            break
                if not old_has_panes:
                    for w in wins:
                        if not (getattr(w, 'created_in_session_name', None) or '').strip():
                            with suppress(Exception):
                                w.created_in_session_name = old_sname
                    if registry.rekey_workspace_os_window(old_os_wid, os_wid, old_sname) is not None:
                        ws_sync.save_desired_open_workspaces()
                        recovered = True
                continue
            if shpool_state.get_os_window_workspace(os_wid, sname) is not None:
                continue
            # Never fabricate generation=1 or trust stale launch --ws-id after moves (P0-4 / D-6):
            # resolve true membership from manifests on `found_host` and re-claim cleanly.
            unregistered_hosts.add(found_host)

    for h in unregistered_hosts:
        _reclaim_recovered_workspaces(boss, h)
    return recovered


def _is_quitting(boss: Any, data: dict[str, Any] | None = None) -> bool:
    """Return True if Kitty is shutting down (via on_quit, Boss flags, or quit close_event)."""
    if registry.is_quitting():
        return True
    if bool(getattr(boss, 'is_quitting', False)) or bool(getattr(boss, 'shutting_down', False)):
        return True
    if isinstance(data, dict) and data.get('reason') == 'quit':
        return True
    return False


def _sync_workspace_owners(boss: Boss) -> bool:
    if _is_quitting(boss):
        return False
    changed = _recover_unregistered_workspaces(boss)
    now = time.monotonic()
    for (os_wid, sname), meta in shpool_state.all_workspaces().items():
        tm = boss.os_window_map.get(os_wid)
        if tm is None:
            shpool_state.unregister_os_window_workspace(os_wid, sname)
            ws_sync.clear_workspace(meta['host'], meta['ws_id'])
            ws_sync.save_desired_open_workspaces()
            continue
        if meta.get('detached') or meta.get('detaching'):
            continue
        host = meta['host']
        ws_id = meta['ws_id']
        if shpool_mux.is_local_host(host):
            local_owners = shpool_mux.read_local_workspace_owners()
            shpool_state.feed_ws_owners(host, local_owners)
            ws_owners = local_owners
        else:
            ws_owners, updated_at = shpool_state.get_ws_owners(host)
            if ws_owners is None or (now - updated_at) > _FALLBACK_OWNER_POLL_STALE_SECONDS:
                _fallback_poll_host_owners(host)
        if not isinstance(ws_owners, dict):
            continue
        info = ws_owners.get(ws_id)
        if not isinstance(info, dict):
            continue
        remote_gen = int(info.get('generation') or 0)
        local_gen = int(meta.get('generation') or 0)
        if remote_gen and local_gen and remote_gen < local_gen:
            continue
        remote_name = (info.get('name') or '').strip()
        if remote_name and shpool_state.update_os_window_workspace_name(os_wid, remote_name, session_name=sname):
            changed = True
        remote_owner = (info.get('owner_client_id') or '').strip()
        if remote_owner and remote_owner != meta.get('client_id'):
            new_owner_host = (info.get('owner_host') or '').strip() or 'another client'
            ws_sync.clear_workspace(host, ws_id)
            shpool_mux.transition_os_window_to_taken_over(
                boss,
                os_wid,
                host,
                ws_id,
                remote_name or meta.get('ws_name') or ws_id,
                new_owner_host,
                shpool_state,
            )
            changed = True
    return changed


def _cleanup_floating_panels() -> None:
    from kitty_mux import panel_proto
    kpid = os.getpid()
    for kind in ('hotkeys', 'sp'):
        panel_proto.close_panel_if_live(kind, kpid)


def _tick_step(label: str, fn: Any) -> Any:
    try:
        return fn()
    except Exception as exc:
        log_error(f'kitty_mux.watcher tick[{label}] error: {exc}')
        return None


def _sync_live_cwds_to_user_vars(boss: Boss) -> bool:
    """Sync live telemetry `session_cwds` back into each managed pane's `user_vars['remote_cwd']`.

    Prevents stale `remote_cwd` drift after `cd <dir> && <app>` (where shell OSC 7 never fires)
    so tab bar fallbacks, splits, new tabs, link-picker, and `kmux` popup all share one CWD truth.
    """
    changed = False
    for window in list(getattr(boss, 'all_windows', ()) or ()):
        if getattr(window, 'destroyed', False):
            continue
        ctx = telemetry.detect_remote_context(window)
        sess = (ctx.get('session') or '').strip()
        host = (ctx.get('host') or '').strip()
        if not sess or not host:
            continue
        live_cwd = telemetry.get_fresh_session_cwd(host, sess)
        if not live_cwd:
            continue
        uv = getattr(window, 'user_vars', None)
        if not isinstance(uv, dict):
            continue
        if uv.get('remote_cwd') != live_cwd:
            uv['remote_cwd'] = live_cwd
            wid = getattr(window, 'id', None)
            if wid is not None:
                _LAST_REPORTED_CWD[wid] = live_cwd
            changed = True
    return changed


def _is_window_using_alt_screen(window: Any) -> bool:
    if window is None or getattr(window, 'destroyed', False):
        return False
    screen = getattr(window, 'screen', None)
    if screen is None:
        return False
    fn = getattr(screen, 'is_using_alternate_linebuf', None)
    if callable(fn):
        with suppress(Exception):
            return bool(fn())
    fn_main = getattr(screen, 'is_main_linebuf', None)
    if callable(fn_main):
        with suppress(Exception):
            return not bool(fn_main())
    return False


def _is_local_window(window: Any) -> bool:
    ctx = telemetry.detect_remote_context(window)
    host = (ctx.get('host') or '').strip()
    return (not host) or bool(ctx.get('is_local')) or telemetry.is_local_host(host)


def _bounce_window_pty_size(boss: Any, window: Any, *, delay: float = _ALT_SCREEN_BOUNCE_DELAY_SECONDS) -> bool:
    """Trigger a brief 1-row/1-col PTY resize bounce so alt-screen TUIs perform a full repaint.

    Changes only the child PTY winsize (via Kitty's `window.resize_child`) without altering
    window/tab geometry or triggering Kitty layout saves. Propagates cleanly through local
    shells, `zmx`, and `tmux` to force full-screen TUIs to overwrite kernel TTY injections.
    """
    if boss is None or window is None or getattr(window, 'destroyed', False):
        return False
    if not getattr(window, 'child_is_launched', True):
        return False
    if not _is_window_using_alt_screen(window):
        return False
    resize_fn = getattr(window, 'resize_child', None)
    if not callable(resize_fn):
        return False
    wid = getattr(window, 'id', None)
    if wid is None or wid in _ALT_SCREEN_BOUNCE_INFLIGHT:
        return False

    raw_sz = getattr(window, 'last_reported_pty_size', None)
    if (
        isinstance(raw_sz, (tuple, list))
        and len(raw_sz) == 4
        and int(raw_sz[0]) >= 3
        and int(raw_sz[1]) >= 3
    ):
        orig = (int(raw_sz[0]), int(raw_sz[1]), int(raw_sz[2]), int(raw_sz[3]))
    else:
        screen = getattr(window, 'screen', None)
        s_rows = int(getattr(screen, 'lines', 0) or 0)
        s_cols = int(getattr(screen, 'columns', 0) or 0)
        if s_rows < 3 or s_cols < 3:
            return False
        orig = (s_rows, s_cols, 0, 0)

    bounced = (orig[0] - 1, orig[1] - 1, orig[2], orig[3])
    _ALT_SCREEN_BOUNCE_INFLIGHT.add(wid)
    try:
        resize_fn(bounced)
    except Exception:
        _ALT_SCREEN_BOUNCE_INFLIGHT.discard(wid)
        return False

    def _restore(_tid: int = 0) -> None:
        _ALT_SCREEN_BOUNCE_INFLIGHT.discard(wid)
        if getattr(window, 'destroyed', False):
            return
        win_map = getattr(boss, 'window_id_map', None)
        if isinstance(win_map, dict) and wid not in win_map:
            return
        cur_sz = getattr(window, 'last_reported_pty_size', None)
        # Never clobber a genuine resize that occurred during the bounce window.
        if isinstance(cur_sz, (tuple, list)) and len(cur_sz) == 4 and tuple(int(x) for x in cur_sz) != bounced:
            return
        with suppress(Exception):
            window.resize_child(orig)
        with suppress(Exception):
            refresh_fn = getattr(window, 'refresh', None)
            if callable(refresh_fn):
                refresh_fn()

    try:
        add_timer(_restore, delay, False)
    except Exception:
        _restore(0)
    return True


def _heal_window_alt_screen(
    boss: Any,
    window: Any,
    *,
    from_focus: bool = False,
    mono_now: float | None = None,
) -> bool:
    """Detect kernel TTY noise (e.g. NFS tprintf) on an alt-screen pane and trigger a full redraw."""
    if boss is None or window is None or getattr(window, 'destroyed', False):
        return False
    wid = getattr(window, 'id', None)
    if wid is None:
        return False
    if not _is_window_using_alt_screen(window):
        _ALT_SCREEN_NOISE_STATE.pop(wid, None)
        return False
    as_text_fn = getattr(window, 'as_text', None)
    if not callable(as_text_fn):
        return False
    try:
        text = as_text_fn(as_ansi=False, add_history=False) or ''
    except Exception:
        return False

    matches = tuple(m.strip().lower() for m in _KERNEL_TTY_NOISE_RE.findall(text))
    if not matches:
        _ALT_SCREEN_NOISE_STATE.pop(wid, None)
        return False

    now_m = time.monotonic() if mono_now is None else float(mono_now)
    sig = (len(matches), matches[-4:])
    prev = _ALT_SCREEN_NOISE_STATE.get(wid)
    is_focused = bool(getattr(window, 'is_focused', False)) or from_focus

    should_bounce = False
    focus_retry = False
    if prev is None or prev.get('sig') != sig:
        last_at = float(prev.get('bounced_at', 0.0)) if prev is not None else 0.0
        if prev is None or (now_m - last_at) >= _ALT_SCREEN_BOUNCE_COOLDOWN_SECONDS:
            should_bounce = True
    elif (
        from_focus
        and bool(prev.get('bounced_unfocused'))
        and not bool(prev.get('focus_retried'))
        and (now_m - float(prev.get('bounced_at', 0.0))) >= 1.0
    ):
        should_bounce = True
        focus_retry = True

    if not should_bounce:
        return False

    if not _bounce_window_pty_size(boss, window):
        return False

    _ALT_SCREEN_NOISE_STATE[wid] = {
        'sig': sig,
        'bounced_at': now_m,
        'bounced_unfocused': (False if focus_retry else (not is_focused)),
        'focus_retried': focus_retry,
    }
    return True


def _detect_system_wake_and_heal_alt_screens(
    boss: Any,
    *,
    wall_now: float | None = None,
    mono_now: float | None = None,
) -> int:
    """Detect system sleep/wake via wall-vs-monotonic drift and heal corrupted alt-screens."""
    global _LAST_TICK_WALL, _LAST_TICK_MONO, _POST_WAKE_UNTIL
    if boss is None or not mux_config.feature_enabled('alt_screen_heal', True):
        return 0
    w_now = time.time() if wall_now is None else float(wall_now)
    m_now = time.monotonic() if mono_now is None else float(mono_now)

    woke_from_sleep = False
    if _LAST_TICK_WALL > 0.0 and _LAST_TICK_MONO > 0.0:
        sleep_gap = (w_now - _LAST_TICK_WALL) - (m_now - _LAST_TICK_MONO)
        if sleep_gap >= _WAKE_SLEEP_GAP_SECONDS:
            woke_from_sleep = True
            _POST_WAKE_UNTIL = max(_POST_WAKE_UNTIL, m_now + _POST_WAKE_WATCH_SECONDS)
    _LAST_TICK_WALL = w_now
    _LAST_TICK_MONO = m_now

    if woke_from_sleep:
        def _post_wake_redraw(_tid: int = 0) -> None:
            if _is_quitting(boss):
                return
            with suppress(Exception):
                mux_theme.apply_shader_event(boss, mux_theme.read_theme_mode())
            for w in list(getattr(boss, 'all_windows', ()) or ()):
                if getattr(w, 'destroyed', False):
                    continue
                if _is_local_window(w) and _is_window_using_alt_screen(w):
                    _bounce_window_pty_size(boss, w)

        with suppress(Exception):
            add_timer(_post_wake_redraw, _POST_WAKE_REDRAW_DELAY_SECONDS, False)

    in_post_wake = m_now <= _POST_WAKE_UNTIL
    healed = 0
    live_ids: set[int] = set()
    for w in list(getattr(boss, 'all_windows', ()) or ()):
        wid = getattr(w, 'id', None)
        if wid is not None:
            live_ids.add(wid)
        if getattr(w, 'destroyed', False):
            continue
        if not _is_window_using_alt_screen(w):
            if wid is not None:
                _ALT_SCREEN_NOISE_STATE.pop(wid, None)
            continue
        if in_post_wake or _is_local_window(w):
            if _heal_window_alt_screen(boss, w, from_focus=False, mono_now=m_now):
                healed += 1

    # Prune closed window ids from noise state
    for stale_wid in list(_ALT_SCREEN_NOISE_STATE):
        if stale_wid not in live_ids:
            _ALT_SCREEN_NOISE_STATE.pop(stale_wid, None)
    return healed


def _reset_alt_screen_heal_for_tests() -> None:
    global _LAST_TICK_WALL, _LAST_TICK_MONO, _POST_WAKE_UNTIL
    _LAST_TICK_WALL = 0.0
    _LAST_TICK_MONO = 0.0
    _POST_WAKE_UNTIL = 0.0
    _ALT_SCREEN_NOISE_STATE.clear()
    _ALT_SCREEN_BOUNCE_INFLIGHT.clear()


def _periodic_tick(boss: Boss) -> None:
    """S-4: Per-step error isolation with log_error instead of one blanket suppress."""
    global _LAST_SEEN_TELEMETRY_VERSION, _LAST_SEEN_PLUGIN_DIRTY_VERSION
    if _is_quitting(boss):
        return
    _tick_step('mainthread', mainthread.drain)
    _tick_step('ctl_waiters', lambda: ctl_server.reap_closed_waiters(boss))
    _tick_step('prune_dead_panes', lambda: registry.prune_dead_panes(boss))
    _tick_step('registry_snapshot', registry.flush_registry_snapshot)
    _tick_step('tab_bar_filter', lambda: shpool_state.sync_tab_bar_filter(boss))
    _tick_step('ctl_servers', lambda: ctl_server.sync_servers_for_boss(boss))
    _tick_step('tab_bars', lambda: telemetry.sync_all_tab_bars(boss))
    _tick_step('alt_screen_heal', lambda: _detect_system_wake_and_heal_alt_screens(boss))
    hosts = _tick_step('active_hosts', lambda: _active_remote_hosts(boss)) or set()
    _tick_step('theme_system', lambda: mux_theme.sync_system_theme(boss, hosts=hosts))
    _tick_step('theme_shader', lambda: mux_theme.sync_shader_for_os_windows(boss))
    _tick_step('theme_remote_sync', lambda: mux_theme.sync_remote_hosts(hosts, mux_theme.read_theme_mode()))
    dirty = False

    if _tick_step(
        'attach_grace_expiry',
        lambda: telemetry.consume_expired_attach_grace(list(getattr(boss, 'all_windows', ()) or ())),
    ):
        dirty = True

    if mux_config.feature_enabled('telemetry', True):
        _tick_step('register_poll_hosts', lambda: telemetry.register_poll_hosts(hosts))
        if _tick_step('sync_agent_states', lambda: _sync_local_agent_states(boss)):
            dirty = True
        if _tick_step('sync_live_cwds', lambda: _sync_live_cwds_to_user_vars(boss)):
            dirty = True
        ver = _tick_step('telemetry_version', telemetry.get_telemetry_version)
        if ver is not None and ver != _LAST_SEEN_TELEMETRY_VERSION:
            _LAST_SEEN_TELEMETRY_VERSION = ver
            dirty = True
            if mux_config.feature_enabled('workspaces', True):
                for (ow_id, sn), meta in list(shpool_state.all_workspaces().items()):
                    if not meta.get('detached') and not meta.get('detaching'):
                        ws_sync.schedule_save(boss, ow_id, session_name=sn)

    if mux_config.feature_enabled('workspaces', True):
        _tick_step('ws_save_tick', lambda: ws_sync.process_save_tick(boss))
        if _tick_step('sync_ws_owners', lambda: _sync_workspace_owners(boss)):
            dirty = True
        _tick_step('ws_reattach_tick', lambda: ws_sync.process_auto_reattach_tick(boss))

    if _tick_step('plugin_tick', lambda: mux_plugins.dispatch_lifecycle('on_tick', boss, hosts)):
        dirty = True

    if _tick_step('tunnels', lambda: mux_tunnels.reap_and_poll()):
        dirty = True

    pver = _tick_step('plugin_dirty_version', mux_plugins.get_dirty_version)
    if pver is not None and pver != _LAST_SEEN_PLUGIN_DIRTY_VERSION:
        _LAST_SEEN_PLUGIN_DIRTY_VERSION = pver
        dirty = True

    if dirty:
        _tick_step('mark_dirty', lambda: _mark_all_tab_bars_dirty(boss))


# --- Kitty Watcher Event Entrypoints ---

def on_load(boss: Boss, data: dict[str, Any]) -> None:
    global _TIMER_STARTED
    already_loaded = _TIMER_STARTED or bool(getattr(boss, '_kitty_mux_watcher_timer_started', False))
    _hook_notification_manager(boss, force=already_loaded)
    with suppress(Exception):
        _seed_program_status_cache(boss)
    with suppress(Exception):
        mux_open_url.install_open_url_hook(boss)
    with suppress(Exception):
        mux_theme.install_config_reload_hook(boss)
    with suppress(Exception):
        mux_theme.sync_on_load(boss, hosts=_active_remote_hosts(boss))
    if already_loaded:
        _TIMER_STARTED = True
        return

    with suppress(Exception):
        ctl_server.sync_servers_for_boss(boss)
    with suppress(Exception):
        mainthread.set_keepalive('watcher', True)
    with suppress(Exception):
        registry.gc_stale_registry_snapshots()
        registry.flush_registry_snapshot(force=True)
    if not getattr(boss, '_kitty_mux_atexit_registered', False):
        with suppress(Exception):
            boss._kitty_mux_atexit_registered = True
        atexit.register(_cleanup_floating_panels)
    with suppress(Exception):
        threading.Thread(
            target=panel_proto.reap_orphaned_panels,
            name='kitty-mux-reap-panels',
            daemon=True,
        ).start()
    mux_plugins.load_plugins(force=False)
    mux_plugins.dispatch_lifecycle('on_load', boss, data)

    if mux_config.feature_enabled('telemetry', True):
        telemetry.ensure_poller_started()
        telemetry.request_telemetry_poll()
    with suppress(Exception):
        telemetry.sync_all_tab_bars(boss)

    if mux_config.feature_enabled('session_prefill', True):
        with suppress(Exception):
            mux_session_prefill.on_load(boss, data)

    if mux_config.feature_enabled('workspaces', True):
        # E-5a: seed pending_reattach synchronously BEFORE any event can persist desired set.
        with suppress(Exception):
            ws_sync.load_startup_desired_set()

    if not _TIMER_STARTED:
        _TIMER_STARTED = True
        with suppress(Exception):
            boss._kitty_mux_watcher_timer_started = True

        def _tick_dispatch(_tid: int) -> None:
            wmod = sys.modules.get('kitty_mux.watcher')
            fn = getattr(wmod, '_periodic_tick', None) if wmod is not None else None
            if callable(fn):
                fn(boss)
            else:
                _periodic_tick(boss)

        add_timer(_tick_dispatch, _REFRESH_INTERVAL_SECONDS, True)
        if mux_config.feature_enabled('workspaces', True):
            def _startup_workspaces(_tid: int) -> None:
                _tick_step('startup_recover', lambda: _recover_unregistered_workspaces(boss))
                _tick_step('startup_reattach', lambda: ws_sync.begin_startup_auto_reattach(boss))

            add_timer(_startup_workspaces, 1.0, False)
        if sys.platform == 'darwin':
            add_timer(lambda _tid: panel_proto.prewarm_sp_panel(boss, config_dir=config_dir), 1.5, False)


def on_quit(boss: Boss, window: Window, data: dict[str, Any]) -> None:
    if not data.get('confirmed'):
        return
    mux_plugins.dispatch_lifecycle('on_quit', boss, window, data)
    _cleanup_floating_panels()

    if mux_config.feature_enabled('workspaces', True):
        # Synchronously flush pending layout changes & persist durable desired set BEFORE quit (P0-6)
        with suppress(Exception):
            ws_sync.flush_all_saves(boss, timeout=3.0)
        with suppress(Exception):
            ws_sync.save_desired_open_workspaces()
        shpool_state.mark_all_workspaces_detaching()

    registry.mark_quitting()
    with suppress(Exception):
        mux_tunnels.shutdown_all()
    with suppress(Exception):
        ctl_server.stop_all_servers()
    with suppress(Exception):
        mainthread.set_keepalive('watcher', False)

    if mux_config.feature_enabled('session_prefill', True):
        with suppress(Exception):
            mux_session_prefill.on_quit(boss, window, data)


def on_resize(boss: Boss, window: Window, data: dict[str, Any]) -> None:
    if mux_config.feature_enabled('workspaces', True):
        schedule_workspace_save(boss, _os_window_id_for_window(window), shpool_state.window_session_name(window) or None)
    if mux_config.feature_enabled('session_prefill', True):
        with suppress(Exception):
            mux_session_prefill.on_resize(boss, window, data)
    with suppress(Exception):
        ctl_server.on_window_resized(boss, window)
    mux_plugins.dispatch_lifecycle('on_resize', boss, window, data)


def on_title_change(boss: Boss, window: Window, data: dict[str, Any]) -> None:
    if mux_config.feature_enabled('workspaces', True):
        schedule_workspace_save(boss, _os_window_id_for_window(window), shpool_state.window_session_name(window) or None)
    if mux_config.feature_enabled('session_prefill', True):
        with suppress(Exception):
            mux_session_prefill.on_title_change(boss, window, data)
    mux_plugins.dispatch_lifecycle('on_title_change', boss, window, data)


def on_cmd_startstop(boss: Boss, window: Window, data: dict[str, Any]) -> None:
    if mux_config.feature_enabled('session_prefill', True):
        with suppress(Exception):
            mux_session_prefill.on_cmd_startstop(boss, window, data)
    mux_plugins.dispatch_lifecycle('on_cmd_startstop', boss, window, data)


def on_cwd_change(boss: Boss, window: Window, data: dict[str, Any]) -> None:
    """Handle native OSC 7 CWD updates from Kitty."""
    if window is None or getattr(window, 'destroyed', False):
        return
    wid = getattr(window, 'id', None)
    cwd = remote_context.extract_osc7_cwd((data or {}).get('cwd'))
    if cwd:
        prev_cwd = _LAST_REPORTED_CWD.get(wid) if wid is not None else None
        if wid is not None:
            _LAST_REPORTED_CWD[wid] = cwd
        ctx = telemetry.detect_remote_context(window)
        host = (ctx.get('host') or '').strip()
        sess = (ctx.get('session') or '').strip()
        session_cwd_changed = bool(host and sess and telemetry.note_session_cwd(host, sess, cwd))
        uv_changed = False
        if host:
            uv = getattr(window, 'user_vars', None)
            if isinstance(uv, dict) and uv.get('remote_cwd') != cwd:
                uv['remote_cwd'] = cwd
                uv_changed = True
        if cwd != prev_cwd or uv_changed or session_cwd_changed:
            if mux_config.feature_enabled('workspaces', True):
                schedule_workspace_save(
                    boss,
                    _os_window_id_for_window(window),
                    shpool_state.window_session_name(window) or None,
                )
            _mark_all_tab_bars_dirty(boss)
    if mux_plugins.dispatch_lifecycle('on_cwd_change', boss, window, data):
        _mark_all_tab_bars_dirty(boss)


def _program_status_pane_label(window: Any) -> str:
    ctx = telemetry.detect_remote_context(window)
    cwd = telemetry.resolve_window_cwd(window, ctx=ctx) or ''
    ws_label = tab_model.workspace_or_dir(cwd) if cwd else ''
    if ws_label and ws_label != '~':
        return ws_label
    host = (ctx.get('host') or '').strip()
    sess = (ctx.get('session') or '').strip()
    if host and sess:
        return f'{tab_model.display_host(host)}:{sess}'
    if host:
        return tab_model.display_host(host)
    return ws_label or 'local'


def _emit_program_status_desktop_notification(
    boss: Any,
    window: Any,
    title: str,
    body: str,
) -> None:
    nm = getattr(boss, 'notification_manager', None)
    if nm is None or window is None:
        return
    wid = getattr(window, 'id', None)
    if wid is None:
        return
    with suppress(Exception):
        nc = nm.create_notification_cmd()
        nc.title = title
        nc.body = body
        nc.only_when = OnlyWhen.unfocused
        nc.identifier = f'{_PROG_NOTIF_ID_PREFIX}{wid}'
        nc._kmux_program_status = True
        nm.notify_with_command(nc, wid)


def on_program_status_change(boss: Boss, window: Window, data: dict[str, Any]) -> None:
    """Handle Kitty native OSC 7501 (`program_status`) transitions."""
    if window is None or getattr(window, 'destroyed', False):
        return
    wid = getattr(window, 'id', None)
    raw_records = (data or {}).get('program_status') if isinstance(data, dict) else None
    if raw_records is None:
        raw_records = getattr(window, 'program_status', None)
    rec = tab_model.extract_program_status_record(raw_records)
    status = tab_model.program_status_to_agent_status([rec] if rec else [])
    raw_state = (rec.get('state') or '') if rec else ''
    kind = (rec.get('kind') or '') if rec else ''
    title = (rec.get('title') or '') if rec else ''
    msg = (rec.get('msg') or '') if rec else ''
    app = (rec.get('app') or '') if rec else ''

    prev_status, prev_kind, prev_msg = _LAST_PROGRAM_STATUS.get(wid, ('', '', '')) if wid is not None else ('', '', '')
    if wid is not None:
        if status:
            _LAST_PROGRAM_STATUS[wid] = (status, kind, msg)
        else:
            _LAST_PROGRAM_STATUS.pop(wid, None)

    if status in ('done', 'needs_input', 'error'):
        if _in_shpool_attach_grace(window):
            _clear_window_stale_alerts(boss, window)
            if status in ('done', 'error'):
                telemetry.clear_window_program_status(window, unseen_only=True, from_draw=True)
                _sync_last_program_status(window)
        elif not getattr(window, 'is_focused', False):
            if not _is_window_notify_suppressed(window):
                pane_label = _program_status_pane_label(window)
                if status == 'needs_input':
                    if kind == 'permission':
                        status_label = 'Permission needed'
                    elif kind == 'auth':
                        status_label = 'Auth needed'
                    else:
                        status_label = 'Needs input'
                elif status == 'error':
                    status_label = 'Error'
                else:
                    status_label = 'Done'
                notif_title = title or f'{status_label} ({pane_label})'
                notif_body = msg if msg else (pane_label if title else '')
                if wid is not None:
                    telemetry.record_notification(wid, notif_title, notif_body, kind=status)
                if (status, kind, msg) != (prev_status, prev_kind, prev_msg):
                    _emit_program_status_desktop_notification(boss, window, notif_title, notif_body)
        elif status in ('done', 'error'):
            telemetry.clear_window_program_status(window, unseen_only=True, from_draw=True)
            _sync_last_program_status(window)
            _clear_window_stale_alerts(boss, window)
    elif status in ('', 'idle', 'running'):
        _clear_window_stale_alerts(boss, window)

    mux_plugins.dispatch_lifecycle(
        'on_program_status_change',
        boss,
        window,
        {
            'program_status': raw_records,
            'record': rec,
            'state': raw_state,
            'status': status,
            'prev_status': prev_status,
            'kind': kind,
            'app': app,
            'title': title,
            'msg': msg,
        },
    )
    _mark_all_tab_bars_dirty(boss)


def handle_user_var_change(
    boss: Boss,
    window: Window,
    key: Any,
    val: Any,
    *,
    from_ctl: bool = False,
) -> None:
    """Unified handler for both OSC 1337 `on_set_user_var` and `kmux-ctl set-var` (P0-4 / P1-8)."""
    if not key:
        return
    # P1-8: Kitty 0.51 passes val=None on OSC 1337 SetUserVar=<key> deletion syntax.
    val_str = '' if val is None else (val if isinstance(val, str) else str(val))

    if not from_ctl:
        # P0-2a/b: Never allow terminal output (OSC 1337) to spoof reserved identity
        # or privileged control signals (helpers authenticate out of band via local ctl socket).
        if key in registry.RESERVED_IDENTITY_VARS or key in registry.CONTROL_SIGNAL_VARS:
            registry.sanitize_reserved_user_var(window, key)
            return

        if mux_config.feature_enabled('open_url', True) and key == mux_open_url.USER_VAR_NAME:
            mux_open_url.on_set_user_var(boss, window, {'key': key, 'value': val})
            return

        if mux_config.feature_enabled('session_prefill', True):
            with suppress(Exception):
                mux_session_prefill.on_set_user_var(boss, window, {'key': key, 'value': val})

    # P1-8: Dirty tab bars on badge/mute/name vars regardless of workspaces feature flag.
    if key == 'remote_cwd' or key in var_schema.STRUCTURAL_PANE_VARS_SET:
        if key == 'remote_cwd' and val_str.strip():
            ctx = telemetry.detect_remote_context(window)
            if ctx.get('host') and ctx.get('session'):
                telemetry.note_session_cwd(ctx['host'], ctx['session'], val_str)
        if not from_ctl and mux_config.feature_enabled('workspaces', True):
            schedule_workspace_save(boss, _os_window_id_for_window(window), shpool_state.window_session_name(window) or None)
        _mark_all_tab_bars_dirty(boss)
    elif key in var_schema.RUNTIME_PANE_VARS_SET:
        _mark_all_tab_bars_dirty(boss)

    if mux_plugins.dispatch_lifecycle('on_set_user_var', boss, window, {'key': key, 'value': val}):
        _mark_all_tab_bars_dirty(boss)


def on_set_user_var(boss: Boss, window: Window, data: dict[str, Any]) -> None:
    handle_user_var_change(boss, window, data.get('key'), data.get('value'), from_ctl=False)


def on_color_scheme_preference_change(boss: Boss, window: Window, data: dict[str, Any]) -> None:
    if data and data.get('via_escape_code'):
        return
    is_dark = bool((data or {}).get('is_dark', True))
    with suppress(Exception):
        mux_theme.handle_os_color_scheme_change(boss, is_dark, hosts=_active_remote_hosts(boss))


def on_focus_change(boss: Boss, window: Window, data: dict[str, Any]) -> None:
    if ctl_server.is_screenshot_switching():
        return
    if not data.get('focused'):
        if registry.is_overlay_panel_window(window):
            _mark_all_tab_bars_dirty(boss)
        mux_plugins.dispatch_lifecycle('on_focus_change', boss, window, data)
        return
    with suppress(Exception):
        shpool_state.sync_tab_bar_filter(boss)
        telemetry.sync_all_tab_bars(boss)
    tab = None
    tabref = getattr(window, 'tabref', None)
    if callable(tabref):
        with suppress(Exception):
            tab = tabref()
    dirty = telemetry.clear_tab_alerts(boss, tab, fallback_window=window, from_draw=False)
    if dirty:
        sync_ws = list(getattr(tab, 'windows', ()) or ()) if tab is not None else [window]
        for sw in sync_ws:
            if sw is not None and not getattr(sw, 'destroyed', False):
                _sync_last_program_status(sw)
    ctx = telemetry.detect_remote_context(window)
    if ctx['host'] and ctx.get('session') and not ctx.get('is_local'):
        with suppress(Exception):
            from . import mux_bridge, mux_proto
            if os.path.exists(mux_proto.default_bridge_sock_path()):
                mux_bridge.notify_bridge_control(
                    mux_proto.MSG_FOCUS_HINT,
                    {'host': ctx['host'], 'session': ctx['session']},
                    timeout=0.01,
                )
    if mux_config.feature_enabled('telemetry', True) and ctx['host']:
        telemetry.register_poll_hosts(_active_remote_hosts(boss))
        if telemetry.get_host_telemetry(ctx['host']) is None:
            telemetry.request_telemetry_poll()
    if mux_config.feature_enabled('alt_screen_heal', True):
        with suppress(Exception):
            _heal_window_alt_screen(boss, window, from_focus=True)
    if registry.is_overlay_window(window, tab):
        dirty = True
    if mux_plugins.dispatch_lifecycle('on_focus_change', boss, window, data):
        dirty = True
    if dirty:
        _mark_all_tab_bars_dirty(boss)
    else:
        with suppress(Exception):
            boss.refresh_active_tab_bar()


def _consume_copy_mode_action(boss: Any, window: Any, *, quitting: bool) -> None:
    """Clean up any copy-mode action file and dispatch deferred post-exit actions."""
    uv = getattr(window, 'user_vars', None) or {}
    action_path = (uv.get('kmux_copy_action') or '').strip()
    if not action_path:
        return
    raw_payload = ''
    try:
        with open(action_path, encoding='utf-8') as f:
            raw_payload = f.read().strip()
    except OSError:
        raw_payload = ''
    finally:
        with suppress(OSError):
            os.unlink(action_path)
    if quitting or not raw_payload:
        return
    try:
        payload = json.loads(raw_payload)
    except Exception:
        return
    if not isinstance(payload, dict):
        return
    action = payload.get('action')
    if action not in ('run_in_split', 'run_in_tab'):
        return
    text = payload.get('text')
    if not isinstance(text, str) or not text.strip():
        return
    src_raw = (uv.get('kmux_copy_source') or '').strip()
    source_wid = int(src_raw) if src_raw.isdigit() else None

    def _run_deferred(_timer_id: int | None = None) -> None:
        with suppress(Exception):
            if action == 'run_in_tab':
                actions_workspace.run_text_in_new_tab(boss, source_wid, text)
            else:
                actions_workspace.run_text_in_bottom_split(boss, source_wid, text)

    try:
        add_timer(_run_deferred, 0.02, False)
    except Exception:
        _run_deferred()


_OPEN_EXTERNALLY_EXTS = frozenset({
    '.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.bmp', '.ico', '.pdf',
})


def _resolve_local_file_path(path: str, cwd: str) -> str:
    clean = os.path.expanduser((path or '').strip())
    if not clean:
        return ''
    if os.path.isabs(clean):
        return os.path.normpath(clean)
    eff_cwd = os.path.expanduser((cwd or '').strip())
    if eff_cwd and os.path.isdir(eff_cwd):
        cand = os.path.normpath(os.path.join(eff_cwd, clean))
        if os.path.exists(cand):
            return cand
        with suppress(Exception):
            res = subprocess.run(
                ['git', '-C', eff_cwd, 'rev-parse', '--show-toplevel'],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=1.5,
                check=False,
            )
            if res.returncode == 0:
                root = res.stdout.decode('utf-8', 'ignore').strip()
                if root:
                    git_cand = os.path.normpath(os.path.join(root, clean))
                    if os.path.exists(git_cand):
                        return git_cand
        return cand
    return os.path.normpath(clean)


def _build_remote_open_file_script(path: str, line: int | None) -> str:
    q_path = shlex.quote(path)
    line_arg = f'+{int(line)} ' if isinstance(line, int) and line > 0 else ''
    return (
        'export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"; '
        f'p={q_path}; '
        'case "$p" in '
        '\'~/\'*) p="$HOME/${p#\'~/\'}" ;; '
        '/*) ;; '
        '*) if [ -e "$p" ]; then :; '
        'elif root=$(git rev-parse --show-toplevel 2>/dev/null) && [ -e "$root/$p" ]; then '
        'p="$root/$p"; fi ;; '
        'esac; '
        'ed=$(command -v nvim || echo "${EDITOR:-vi}"); '
        f'exec "$ed" {line_arg}"$p"'
    )


def _open_file_from_link_picker(
    boss: Any,
    source_win: Any,
    *,
    host: str,
    cwd: str,
    path: str,
    line: int | None,
    new_window: bool,
    fallback_url: str = '',
) -> None:
    clean_path = (path or '').strip()
    if not clean_path:
        return
    basename = os.path.basename(clean_path.rstrip('/')) or 'nvim'
    target_tab = None
    if source_win is not None:
        tref = getattr(source_win, 'tabref', None)
        if callable(tref):
            with suppress(Exception):
                target_tab = tref()
    if target_tab is None:
        tm = getattr(boss, 'active_tab_manager', None)
        target_tab = getattr(tm, 'active_tab', None) if tm is not None else None

    if shpool_state.is_local_host(host):
        resolved = _resolve_local_file_path(clean_path, cwd)
        ext = os.path.splitext(resolved)[1].lower()
        if ext in _OPEN_EXTERNALLY_EXTS and os.path.exists(resolved):
            with suppress(Exception):
                boss.open_url(f'file://{resolved}')
            return
        ed_raw = shutil.which('nvim') or os.environ.get('EDITOR') or shutil.which('vim') or 'vi'
        try:
            ed_cmd = shlex.split(ed_raw) or ['vi']
        except ValueError:
            ed_cmd = [ed_raw]
        if isinstance(line, int) and line > 0:
            ed_cmd.append(f'+{line}')
        ed_cmd.append(resolved)
        eff_cwd = cwd if (cwd and os.path.isdir(os.path.expanduser(cwd))) else (
            os.path.dirname(resolved) if os.path.isdir(os.path.dirname(resolved)) else ''
        )
        tab_session = shpool_state.tab_session_name(target_tab) if target_tab is not None else ''
        launch_args: list[str] = []
        if new_window:
            launch_args.extend(['--type=tab', f'--title={basename}', f'--tab-title={basename}'])
            if tab_session:
                launch_args.append(f'--add-to-session={tab_session}')
        else:
            launch_args.extend(['--type=overlay', f'--title={basename}', '--var=kmux_aux_pane=1'])
            src_wid = getattr(source_win, 'id', None) if source_win is not None else None
            if src_wid is not None:
                launch_args.append(f'--next-to=id:{src_wid}')
        if eff_cwd:
            launch_args.append(f'--cwd={os.path.expanduser(eff_cwd)}')
        launch_args.extend(ed_cmd)
        new_win = ctl_server._invoke_kitty_launch(
            boss,
            launch_args,
            op=('new_tab' if new_window else 'overlay'),
            target_tab=target_tab,
            orig_win=source_win,
            use_os_panel=False,
        )
        if new_win is not None and new_window and target_tab is not None:
            os_wid = shpool_state.os_window_id_for_window(source_win) if source_win is not None else None
            with suppress(Exception):
                actions_workspace._place_launched_new_tab(
                    boss, target_tab, new_win, 'after', os_wid=os_wid, tab_session=tab_session,
                )
        return

    if not ssh_util.is_valid_host(host):
        return
    remote_script = _build_remote_open_file_script(clean_path, line)
    ctx = shpool_state.detect_remote_context(source_win) if source_win is not None else {}
    ws_meta = shpool_state.get_workspace_for_window(source_win) if source_win is not None else None
    sess = (ctx.get('session') or '').strip()
    ws_id = str((ws_meta.get('ws_id') if ws_meta else '') or '').strip()
    src_wid = getattr(source_win, 'id', None) if source_win is not None else None
    req: dict[str, Any] = {
        'cmd': ['sh', '-c', remote_script],
        'title': basename,
        'ephemeral': (not new_window),
    }
    if cwd and cwd != '.':
        req['cwd'] = cwd
    if not new_window:
        req['in_pane'] = True
    else:
        req['location'] = 'after'
    if src_wid is not None:
        req['caller_wid'] = int(src_wid)
    if sess:
        req['caller_session'] = sess
    if ws_id:
        req['caller_ws_id'] = ws_id

    op = 'new_tab' if new_window else 'overlay'
    res = None
    with suppress(Exception):
        res = ctl_server._op_launch(boss, host, op, req)
    if isinstance(res, dict) and res.get('ok'):
        return

    # Fallback for plain unmanaged SSH panes: direct SSH launch in overlay or tab.
    full_remote = f'cd {shlex.quote(cwd)} 2>/dev/null; {remote_script}' if (cwd and cwd != '.') else remote_script
    tab_session = shpool_state.tab_session_name(target_tab) if target_tab is not None else ''
    launch_args = [
        '--type=tab' if new_window else '--type=overlay',
        f'--title={basename}',
        f'--var=kmux_ctl_host={host}',
    ]
    if new_window:
        launch_args.append(f'--tab-title={basename}')
        if tab_session:
            launch_args.append(f'--add-to-session={tab_session}')
    else:
        launch_args.append('--var=kmux_aux_pane=1')
        if src_wid is not None:
            launch_args.append(f'--next-to=id:{src_wid}')
    launch_args.extend(
        ssh_util.ssh_argv(host, full_remote, force_tty=True, batch_mode=True, connect_timeout=4, options=('-q',))
    )
    with suppress(Exception):
        ctl_server._invoke_kitty_launch(
            boss,
            launch_args,
            op=op,
            target_tab=target_tab,
            orig_win=source_win,
            use_os_panel=False,
        )


def _consume_link_picker_action(boss: Any, window: Any, *, quitting: bool) -> None:
    """Clean up builtin link-picker temp files and dispatch deferred post-exit actions."""
    uv = getattr(window, 'user_vars', None) or {}
    action_path = (uv.get('kmux_lp_action') or '').strip()
    state_path = (uv.get('kmux_lp_state') or '').strip()
    if not action_path and not state_path:
        return

    raw_payload = ''
    if action_path:
        try:
            with open(action_path, encoding='utf-8') as f:
                raw_payload = f.read().strip()
        except OSError:
            raw_payload = ''
        finally:
            with suppress(OSError):
                os.unlink(action_path)

    payload: dict[str, Any] | None = None
    if not quitting and raw_payload:
        with suppress(Exception):
            parsed = json.loads(raw_payload)
            if isinstance(parsed, dict):
                payload = parsed

    action = str(payload.get('action') or '').strip() if payload else ''
    keep_state_file = (action == 'relaunch_centered') and bool(state_path) and os.path.isfile(state_path)
    if state_path and not keep_state_file:
        with suppress(OSError):
            os.unlink(state_path)

    if quitting or not payload or not action:
        return

    src_raw = (uv.get('kmux_lp_source') or '').strip()
    source_wid = int(src_raw) if src_raw.isdigit() else None
    host = (uv.get('kmux_lp_host') or 'local').strip() or 'local'
    cwd = str(payload.get('cwd') or uv.get('kmux_lp_cwd') or '.').strip() or '.'

    def _run_deferred(_timer_id: int | None = None) -> None:
        source_win = boss.window_id_map.get(source_wid) if source_wid is not None else None
        if source_win is None or getattr(source_win, 'destroyed', False):
            source_win = getattr(boss, 'active_window', None)
        if action == 'open_url':
            url = str(payload.get('url') or '').strip()
            if not url:
                return
            if mux_open_url._is_valid_http_url(url):
                mux_open_url.open_url_for_window(boss, source_win, url)
            else:
                with suppress(Exception):
                    boss.open_url(url)
        elif action == 'open_file':
            _open_file_from_link_picker(
                boss,
                source_win,
                host=host,
                cwd=cwd,
                path=str(payload.get('path') or ''),
                line=payload.get('line') if isinstance(payload.get('line'), int) else None,
                new_window=bool(payload.get('new_window', False)),
                fallback_url=str(payload.get('url') or ''),
            )
        elif action == 'relaunch_centered' and state_path:
            mode = str(payload.get('mode') or 'list').strip()
            with suppress(Exception):
                from kitty_mux import actions_admin
                actions_admin.launch_builtin_link_picker(
                    boss,
                    source_win,
                    None,
                    host=host,
                    cwd=cwd,
                    centered=True,
                    initial_mode=mode,
                    state_file=state_path,
                )

    try:
        add_timer(_run_deferred, 0.02, False)
    except Exception:
        _run_deferred()


def on_close(boss: Boss, window: Window, data: dict[str, Any]) -> None:
    quitting = _is_quitting(boss, data)
    if quitting:
        registry.mark_quitting()
    with suppress(Exception):
        _consume_copy_mode_action(boss, window, quitting=quitting)
    with suppress(Exception):
        _consume_link_picker_action(boss, window, quitting=quitting)
    # Capture workspace metadata and run close hooks BEFORE unregistering pane identity
    os_wid = _os_window_id_for_window(window)
    meta = shpool_state.get_workspace_for_window(window) if mux_config.feature_enabled('workspaces', True) else None
    was_placeholder = registry.is_placeholder_window(window)
    with suppress(Exception):
        ctl_server.notify_window_closed(window)
    if not quitting:
        with suppress(Exception):
            ctl_server.on_window_closed(boss, window)
    if telemetry.clear_notification(window.id):
        _mark_all_tab_bars_dirty(boss)
    telemetry.clear_window_attach(window.id)
    with suppress(Exception):
        telemetry.sync_all_tab_bars(boss)

    if not quitting and mux_config.feature_enabled('session_prefill', True):
        with suppress(Exception):
            mux_session_prefill.on_close(boss, window, data)

    mux_plugins.dispatch_lifecycle('on_close', boss, window, data)
    wid_closing = getattr(window, 'id', None)
    if wid_closing is not None:
        _ALT_SCREEN_NOISE_STATE.pop(wid_closing, None)
        _ALT_SCREEN_BOUNCE_INFLIGHT.discard(wid_closing)
        _LAST_PROGRAM_STATUS.pop(wid_closing, None)
        _LAST_REPORTED_CWD.pop(wid_closing, None)
    registry.unregister_pane(wid_closing)

    if quitting:
        return
    if not mux_config.feature_enabled('workspaces', True):
        return
    if os_wid is None or not meta:
        return
    sname = meta.get('session_name') or shpool_state.make_kitty_session_name(meta['host'], meta['ws_id'])
    tm = boss.os_window_map.get(os_wid)

    def _count_remaining_session_windows(*, include_placeholders: bool) -> int:
        if tm is None:
            return 0
        cnt = 0
        for t in getattr(tm, 'tabs', ()):
            for w in getattr(t, 'windows', ()):
                if w.id == window.id or getattr(w, 'destroyed', False):
                    continue
                if shpool_state.window_session_name(w) != sname:
                    continue
                if not include_placeholders and registry.is_placeholder_window(w):
                    continue
                cnt += 1
        return cnt

    if meta.get('detaching'):
        if os_wid not in boss.os_window_map:
            shpool_state.unregister_os_window_workspace(os_wid, sname)
            ws_sync.clear_workspace(meta['host'], meta['ws_id'])
            ws_sync.save_desired_open_workspaces()
        return

    if meta.get('detached') or was_placeholder:
        # P1-4 #7.7: unregister detached workspace as soon as its last placeholder tab closes
        if os_wid not in boss.os_window_map or _count_remaining_session_windows(include_placeholders=True) == 0:
            shpool_state.unregister_os_window_workspace(os_wid, sname)
            ws_sync.clear_workspace(meta['host'], meta['ws_id'])
            ws_sync.save_desired_open_workspaces()
            with suppress(Exception):
                shpool_state.sync_tab_bar_filter(boss)
        return

    remaining = _count_remaining_session_windows(include_placeholders=False)
    host = meta['host']
    ws_id = meta['ws_id']
    client_id = meta['client_id']

    if remaining == 0:
        ws_sync.clear_workspace(host, ws_id)
        shpool_state.unregister_os_window_workspace(os_wid, sname)
        ws_sync.save_desired_open_workspaces()

        def _check_and_delete() -> None:
            shpool_mux.delete_workspace_if_owner(host, ws_id, client_id)

        threading.Thread(target=_check_and_delete, name=f'kitty-mux-ws-cleanup-{ws_id}', daemon=True).start()
        return

    schedule_workspace_save(boss, os_wid, sname)
