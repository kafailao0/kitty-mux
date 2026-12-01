"""Unified Kitty global watcher for kitty-mux.

Coordinates:
  - Window-level local/remote shpool workspaces (layout saves, takeover/reattach, auto-reattach)
  - Async telemetry, agent_status badges, OSC 99 notification mirroring & tab-bar auto-hide
  - Session autosave & restored-prompt command prefill
  - OSC 1337 SetUserVar=open_url remote HTTP(S) URL opener
  - External `~/.config/kitty/kitty_mux.d/*.py` plugin lifecycle hooks
"""

from __future__ import annotations

from contextlib import suppress
import json
import os
import signal
import sys
import threading
import time
from typing import Any

from kitty.boss import Boss
from kitty.constants import config_dir
from kitty.fast_data_types import add_timer, remove_timer, wakeup_main_loop
from kitty.notifications import OnlyWhen
from kitty.window import Window

_PKG_PARENT = (
    os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    if '__file__' in globals()
    else config_dir
)
if _PKG_PARENT not in sys.path:
    sys.path.insert(0, _PKG_PARENT)

from kitty_mux import config as mux_config
from kitty_mux import ctl_server
from kitty_mux import mainthread
from kitty_mux import manifest
from kitty_mux import mux as shpool_mux
from kitty_mux import open_url as mux_open_url
from kitty_mux import plugins as mux_plugins
from kitty_mux import registry
from kitty_mux import session_prefill as mux_session_prefill
from kitty_mux import ssh_util
from kitty_mux import state as shpool_state
from kitty_mux import telemetry
from kitty_mux import zmx

_REFRESH_INTERVAL_SECONDS = 2.0
_WORKSPACE_SAVE_DEBOUNCE_SECONDS = 1.5
_FALLBACK_OWNER_POLL_STALE_SECONDS = 10.0

_TIMER_STARTED = False
_LAST_SEEN_TELEMETRY_VERSION = -1
_LAST_SEEN_PLUGIN_DIRTY_VERSION = -1
_WS_SAVE_GEN: dict[tuple[int, str], int] = {}
_WS_LAST_SAVED_SIG: dict[tuple[int, str], str] = {}
_AUTO_REATTACH_DONE = False
_FALLBACK_POLL_INFLIGHT: set[str] = set()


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
                if getattr(cmd, 'channel_id', None) == window.id:
                    with suppress(Exception):
                        nm.close_notification(nid)
                    with suppress(Exception):
                        nm.purge_notification(cmd)
                    changed = True
    return changed


def _hook_notification_manager(boss: Boss) -> None:
    nm = getattr(boss, 'notification_manager', None)
    if nm is None or getattr(nm, '_kitty_mux_notify_hook_rev', 0) >= 3:
        return
    orig = getattr(nm, '_kitty_mux_orig_notify_with_command', None) or nm.notify_with_command
    nm._kitty_mux_orig_notify_with_command = orig

    def _wrapped(cmd: Any, channel_id: int, *args: Any, **kwargs: Any) -> Any:
        win = boss.window_id_map.get(channel_id)
        if (
            win is not None
            and not getattr(win, 'is_focused', False)
            and _in_shpool_attach_grace(win)
            and getattr(cmd, 'only_when', None) != OnlyWhen.always
        ):
            return None
        res = orig(cmd, channel_id, *args, **kwargs)
        if res is not None:
            with suppress(Exception):
                if win is not None and not getattr(win, 'is_focused', False):
                    uv = getattr(win, 'user_vars', None) or {}
                    agent_st = (uv.get('agent_status') or '').strip()
                    if agent_st != 'running' and not _in_shpool_attach_grace(win):
                        title = getattr(cmd, 'title', '') or 'Notification'
                        body = getattr(cmd, 'body', '') or ''
                        telemetry.record_notification(channel_id, title, body, kind='osc99')
                        _mark_all_tab_bars_dirty(boss)
        return res

    nm.notify_with_command = _wrapped
    nm._kitty_mux_notify_hook_rev = 3


def _sync_local_agent_states(boss: Boss) -> bool:
    changed = False
    for window in boss.all_windows:
        uv = getattr(window, 'user_vars', None) or {}
        st = (uv.get('agent_status') or '').strip()
        if st == 'done' and getattr(window, 'is_focused', False):
            with suppress(Exception):
                window.set_user_var('agent_status', 'idle')
                changed = True
        elif _in_shpool_attach_grace(window):
            if getattr(window, 'needs_attention', False) or telemetry.get_notification(window.id) is not None:
                if _clear_window_stale_alerts(boss, window):
                    changed = True
            if st in ('done', 'error'):
                with suppress(Exception):
                    window.set_user_var('agent_status', 'idle')
                    changed = True
        elif st == 'running' and (
            getattr(window, 'needs_attention', False)
            or telemetry.get_notification(window.id) is not None
        ):
            if _clear_window_stale_alerts(boss, window):
                changed = True
    return changed


# --- Workspace persistence & takeover ---

def _cancel_ws_save_timer(os_wid: int, session_name: str | None = None) -> None:
    # Invalidate pending one-shot debounce callbacks via generation counter
    # (avoids calling glfwRemoveTimer on Cocoa one-shot NSTimers, which can SIGSEGV).
    if session_name is not None:
        key = (os_wid, session_name)
        _WS_SAVE_GEN[key] = _WS_SAVE_GEN.get(key, 0) + 1
    else:
        for key in [k for k in _WS_SAVE_GEN if k[0] == os_wid]:
            _WS_SAVE_GEN[key] = _WS_SAVE_GEN.get(key, 0) + 1


def schedule_workspace_save(
    boss: Boss,
    os_wid: int | None,
    session_name: str | None = None,
) -> None:
    if os_wid is None or not mux_config.feature_enabled('workspaces', True):
        return
    meta = shpool_state.get_os_window_workspace(os_wid, session_name)
    if not meta or meta.get('detached') or meta.get('detaching'):
        return
    sname = meta.get('session_name') or shpool_state.make_kitty_session_name(meta['host'], meta['ws_id'])
    key = (os_wid, sname)
    gen = _WS_SAVE_GEN.get(key, 0) + 1
    _WS_SAVE_GEN[key] = gen

    def _fire(_tid: int | None) -> None:
        if _WS_SAVE_GEN.get(key) != gen:
            return
        _flush_workspace_save(boss, os_wid, sname)

    add_timer(_fire, _WORKSPACE_SAVE_DEBOUNCE_SECONDS, False)


def _flush_workspace_save(boss: Boss, os_wid: int, session_name: str) -> None:
    meta = shpool_state.get_os_window_workspace(os_wid, session_name)
    if not meta or meta.get('detached') or meta.get('detaching'):
        return
    tm = boss.os_window_map.get(os_wid)
    if tm is None:
        return
    ws_data = shpool_mux.serialize_tab_manager_to_workspace(tm, meta, shpool_state)
    if ws_data is None:
        return
    key = (os_wid, session_name)
    sig = json.dumps(
        {
            'tabs': ws_data.get('tabs'),
            'active_tab_idx': ws_data.get('active_tab_idx'),
            'next_pane_seq': ws_data.get('next_pane_seq'),
        },
        sort_keys=True,
        separators=(',', ':'),
    )
    if _WS_LAST_SAVED_SIG.get(key) == sig:
        return
    _WS_LAST_SAVED_SIG[key] = sig

    host = meta['host']
    ws_id = meta['ws_id']
    client_id = meta['client_id']

    def _on_save_done(res: Any, _exc: BaseException | None) -> None:
        ok, data, _err = res if isinstance(res, tuple) and len(res) == 3 else (False, {}, '')
        if isinstance(data, dict) and data.get('error') == 'taken_over':
            new_owner = data.get('owner_host') or 'another client'
            shpool_mux.transition_os_window_to_taken_over(
                boss,
                os_wid,
                host,
                ws_id,
                meta.get('ws_name') or ws_id,
                new_owner,
                shpool_state,
            )
            _mark_all_tab_bars_dirty(boss)
        elif ok and isinstance(data, dict) and data.get('name'):
            if shpool_state.update_os_window_workspace_name(os_wid, data['name'], session_name=session_name):
                _mark_all_tab_bars_dirty(boss)

    mainthread.run_async(
        lambda: shpool_mux.save_workspace(host, ws_data, client_id),
        _on_save_done,
        name=f'kitty-mux-ws-save-{ws_id}',
    )


def _reattach_workspace_in_place(boss: Boss, os_wid: int, host: str, ws_id: str) -> None:
    if not registry.mark_attaching(host, ws_id):
        return
    cid, ohost = shpool_mux.get_client_identity()
    sname = shpool_state.make_kitty_session_name(host, ws_id)

    def _on_reattach_done(res: Any, exc: BaseException | None) -> None:
        registry.clear_attaching(host, ws_id)
        ws_data, err = res if (exc is None and isinstance(res, tuple)) else (None, str(exc))
        if ws_data is not None:
            _WS_LAST_SAVED_SIG.pop((os_wid, sname), None)
            shpool_mux.rebuild_workspace_in_os_window(
                boss,
                os_wid,
                host,
                ws_data,
                shpool_state,
                client_id=cid,
                owner_host=ohost,
            )
            _mark_all_tab_bars_dirty(boss)
        elif err:
            target = boss.active_window
            if target is not None:
                with suppress(Exception):
                    nc = boss.notification_manager.create_notification_cmd()
                    nc.title = f'Reconnect failed ({host})'
                    nc.body = str(err)
                    nc.only_when = OnlyWhen.always
                    boss.notification_manager.notify_with_command(nc, target.id)

    mainthread.run_async(
        lambda: shpool_mux.claim_workspace(host, ws_id, client_id=cid, owner_host=ohost),
        _on_reattach_done,
        name=f'kitty-mux-ws-reattach-{ws_id}',
    )


def _auto_reattach_saved_workspaces(boss: Boss) -> None:
    global _AUTO_REATTACH_DONE
    if _AUTO_REATTACH_DONE or not mux_config.feature_enabled('workspaces', True):
        return
    _AUTO_REATTACH_DONE = True
    saved = shpool_state.load_open_workspaces_snapshot()
    if not saved:
        return
    shpool_state.clear_open_workspaces_snapshot()

    cid, ohost = shpool_mux.get_client_identity()
    group_to_os_wid: dict[Any, int] = {}
    for item in saved:
        host = (item.get('host') or '').strip()
        ws_id = (item.get('ws_id') or '').strip()
        group_key = item.get('os_window_group')
        if not host or not ws_id:
            continue
        if shpool_state.find_workspace(host, ws_id) is not None:
            continue
        if not registry.mark_attaching(host, ws_id):
            continue

        def _on_done(
            res: Any,
            exc: BaseException | None,
            h: str = host,
            w: str = ws_id,
            gkey: Any = group_key,
        ) -> None:
            registry.clear_attaching(h, w)
            ws_data, _err = res if (exc is None and isinstance(res, tuple)) else (None, str(exc))
            if ws_data is not None:
                if shpool_state.find_workspace(h, w) is not None:
                    return
                target_wid = group_to_os_wid.get(gkey) if gkey is not None else None
                if target_wid is not None and target_wid in boss.os_window_map:
                    shpool_mux.open_workspace_in_os_window(
                        boss, target_wid, h, ws_data, shpool_state, client_id=cid, owner_host=ohost
                    )
                else:
                    new_wid = shpool_mux.open_workspace_in_new_os_window(
                        boss, h, ws_data, shpool_state, client_id=cid, owner_host=ohost
                    )
                    if new_wid is not None and gkey is not None:
                        group_to_os_wid[gkey] = new_wid
                _mark_all_tab_bars_dirty(boss)

        mainthread.run_async(
            lambda h=host, w=ws_id: shpool_mux.claim_workspace(h, w, client_id=cid, owner_host=ohost),
            _on_done,
            name=f'kitty-mux-autoreattach-{ws_id}',
        )


def _fallback_poll_host_owners(host: str) -> None:
    if host in _FALLBACK_POLL_INFLIGHT:
        return
    _FALLBACK_POLL_INFLIGHT.add(host)

    def _worker() -> None:
        try:
            if not shpool_state.is_control_master_alive(host):
                return
            rows, err = shpool_mux.list_workspaces(host)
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


def _recover_unregistered_workspaces(boss: Boss) -> bool:
    """Re-register workspace sessions restored by Kitty crash/logout recovery from pane user_vars."""
    recovered = False
    cid, ohost = shpool_mux.get_client_identity()
    for os_wid, tm in list((getattr(boss, 'os_window_map', None) or {}).items()):
        # Group windows in this OS window by (host, ws_id) so multi-session OS windows recover cleanly.
        groups: dict[tuple[str, str], dict[str, Any]] = {}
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
                wname = (ident.get('ws_name') or '').strip()
                key = (h, wid)
                grp = groups.setdefault(
                    key,
                    {'ws_name': wname or wid, 'max_seq': 0, 'is_placeholder': False, 'windows': []},
                )
                if wname:
                    grp['ws_name'] = wname
                if ident.get('is_placeholder'):
                    grp['is_placeholder'] = True
                sess = (ident.get('session') or '').strip()
                parsed_pty = zmx.parse_pty_name(sess)
                if parsed_pty is not None and parsed_pty[0] == wid:
                    grp['max_seq'] = max(grp['max_seq'], parsed_pty[1])
                grp['windows'].append(w)

        for (found_host, found_ws_id), grp in groups.items():
            sname = shpool_state.make_kitty_session_name(found_host, found_ws_id)
            for w in grp['windows']:
                if not (getattr(w, 'created_in_session_name', None) or '').strip():
                    with suppress(Exception):
                        w.created_in_session_name = sname
            if shpool_state.get_os_window_workspace(os_wid, sname) is not None:
                continue
            shpool_state.register_os_window_workspace(
                os_wid,
                host=found_host,
                ws_id=found_ws_id,
                ws_name=grp['ws_name'] or found_ws_id,
                client_id=cid,
                owner_host=ohost,
                generation=1,
                next_pane_seq=max(2, grp['max_seq'] + 1),
                detached=bool(grp['is_placeholder']),
                session_name=sname,
            )
            recovered = True
    return recovered


def _sync_workspace_owners(boss: Boss) -> bool:
    changed = _recover_unregistered_workspaces(boss)
    now = time.monotonic()
    for (os_wid, sname), meta in shpool_state.all_workspaces().items():
        tm = boss.os_window_map.get(os_wid)
        if tm is None:
            shpool_state.unregister_os_window_workspace(os_wid, sname)
            _cancel_ws_save_timer(os_wid, sname)
            _WS_LAST_SAVED_SIG.pop((os_wid, sname), None)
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
            _cancel_ws_save_timer(os_wid, sname)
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
    state_dir = os.path.expanduser('~/.local/state/kitty')
    kpid = os.getpid()
    for prefix in ('hotkeys-panel', 'sp-panel'):
        pid_file = os.path.join(state_dir, f'{prefix}-{kpid}.pid')
        if os.path.exists(pid_file):
            with suppress(OSError, ValueError):
                with open(pid_file, encoding='utf-8') as f:
                    ppid = int(f.read().strip())
                os.kill(ppid, signal.SIGTERM)
        for p in (
            pid_file,
            os.path.join(state_dir, f'{prefix}-rc-{kpid}.sock'),
            os.path.join(state_dir, f'{prefix}-visible-{kpid}'),
            os.path.join(state_dir, f'{prefix}-host-{kpid}'),
            os.path.join(state_dir, f'{prefix}-tabs-{kpid}.json'),
        ):
            with suppress(OSError):
                if os.path.exists(p):
                    os.unlink(p)


def _periodic_tick(boss: Boss) -> None:
    global _LAST_SEEN_TELEMETRY_VERSION, _LAST_SEEN_PLUGIN_DIRTY_VERSION
    with suppress(Exception):
        mainthread.drain()
        shpool_state.sync_tab_bar_filter(boss)
        ctl_server.sync_servers_for_boss(boss)
        telemetry.sync_all_tab_bars(boss)
        hosts = _active_remote_hosts(boss)
        dirty = False

        if mux_config.feature_enabled('telemetry', True):
            telemetry.register_poll_hosts(hosts)
            if _sync_local_agent_states(boss):
                dirty = True
            ver = telemetry.get_telemetry_version()
            if ver != _LAST_SEEN_TELEMETRY_VERSION:
                _LAST_SEEN_TELEMETRY_VERSION = ver
                dirty = True

        if mux_config.feature_enabled('workspaces', True):
            if _sync_workspace_owners(boss):
                dirty = True

        if mux_plugins.dispatch_lifecycle('on_tick', boss, hosts):
            dirty = True

        pver = mux_plugins.get_dirty_version()
        if pver != _LAST_SEEN_PLUGIN_DIRTY_VERSION:
            _LAST_SEEN_PLUGIN_DIRTY_VERSION = pver
            dirty = True

        if dirty:
            _mark_all_tab_bars_dirty(boss)


# --- Kitty Watcher Event Entrypoints ---

def on_load(boss: Boss, data: dict[str, Any]) -> None:
    global _TIMER_STARTED
    _hook_notification_manager(boss)
    with suppress(Exception):
        mux_open_url.install_open_url_hook(boss)
    with suppress(Exception):
        ctl_server.sync_servers_for_boss(boss)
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

    if not _TIMER_STARTED:
        _TIMER_STARTED = True
        add_timer(lambda _tid: _periodic_tick(boss), _REFRESH_INTERVAL_SECONDS, True)
        if mux_config.feature_enabled('workspaces', True):
            add_timer(lambda _tid: _auto_reattach_saved_workspaces(boss), 1.0, False)


def on_quit(boss: Boss, window: Window, data: dict[str, Any]) -> None:
    if not data.get('confirmed'):
        return
    mux_plugins.dispatch_lifecycle('on_quit', boss, window, data)
    _cleanup_floating_panels()

    if mux_config.feature_enabled('session_prefill', True):
        with suppress(Exception):
            mux_session_prefill.on_quit(boss, window, data)

    if mux_config.feature_enabled('workspaces', True):
        with suppress(Exception):
            shpool_state.save_open_workspaces_snapshot(boss)
        shpool_state.mark_all_workspaces_detaching()
        for (os_wid, sname) in list(_WS_SAVE_GEN):
            _cancel_ws_save_timer(os_wid, sname)


def on_resize(boss: Boss, window: Window, data: dict[str, Any]) -> None:
    if mux_config.feature_enabled('workspaces', True):
        schedule_workspace_save(boss, _os_window_id_for_window(window), shpool_state.window_session_name(window) or None)
    if mux_config.feature_enabled('session_prefill', True):
        with suppress(Exception):
            mux_session_prefill.on_resize(boss, window, data)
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


def on_set_user_var(boss: Boss, window: Window, data: dict[str, Any]) -> None:
    key = data.get('key')
    val = data.get('value')
    uv_w = getattr(window, 'user_vars', None)

    # P0-2b: Never allow terminal output (OSC 1337) to overwrite reserved identity vars.
    if key in registry.RESERVED_IDENTITY_VARS:
        registry.sanitize_reserved_user_var(window, key)
        return

    if mux_config.feature_enabled('open_url', True) and key == mux_open_url.USER_VAR_NAME:
        mux_open_url.on_set_user_var(boss, window, data)
        return

    # P0-2a: Privileged helper control signals require per-window KMUX_CTL_NONCE.
    if key == 'kmux_reconnect_host':
        if isinstance(uv_w, dict):
            uv_w.pop('kmux_reconnect_host', None)
        if isinstance(val, str):
            rec, payload = registry.verify_control_nonce(getattr(window, 'id', None), val, require_placeholder=False)
            if rec is not None:
                target_host = (rec.get('host') or payload or '').strip()
                if target_host and (ssh_util.is_local_host(target_host) or ssh_util.is_valid_host(target_host)):
                    mux_plugins.trigger_reconnect_host(boss, target_host, window)
        return

    if key == 'kmux_pane_session':
        if isinstance(uv_w, dict):
            uv_w.pop('kmux_pane_session', None)
        if isinstance(val, str):
            rec, payload = registry.verify_control_nonce(getattr(window, 'id', None), val, require_placeholder=False)
            if rec is not None and payload and zmx.is_valid_session_name(payload):
                wid = getattr(window, 'id', None)
                if wid is not None:
                    registry.update_pane_workspace(
                        wid,
                        ws_id=rec.get('ws_id') or '',
                        host=rec.get('host') or '',
                        session=payload.strip(),
                    )
                    if isinstance(uv_w, dict):
                        uv_w['shpool_session'] = payload.strip()
                    _mark_all_tab_bars_dirty(boss)
        return

    if mux_config.feature_enabled('session_prefill', True):
        with suppress(Exception):
            mux_session_prefill.on_set_user_var(boss, window, data)

    if mux_config.feature_enabled('workspaces', True):
        if key == 'shpool_reattach':
            if isinstance(uv_w, dict):
                uv_w.pop('shpool_reattach', None)
            if isinstance(val, str):
                rec, payload = registry.verify_control_nonce(
                    getattr(window, 'id', None), val, require_placeholder=True
                )
                if rec is not None and payload == 'reconnect':
                    os_wid = _os_window_id_for_window(window) or 0
                    host = (rec.get('host') or '').strip()
                    ws_id = (rec.get('ws_id') or '').strip()
                    if os_wid and host and ws_id:
                        _reattach_workspace_in_place(boss, os_wid, host, ws_id)
            return

        if key == 'shpool_taken_over':
            if isinstance(uv_w, dict):
                uv_w.pop('shpool_taken_over', None)
            if isinstance(val, str):
                rec, payload = registry.verify_control_nonce(
                    getattr(window, 'id', None), val, require_placeholder=False
                )
                if rec is not None and payload.strip():
                    os_wid = _os_window_id_for_window(window)
                    meta = shpool_state.get_workspace_for_window(window)
                    if os_wid is not None and meta and not meta.get('detached'):
                        clean_owner = ''.join(
                            ch for ch in payload.strip() if not manifest.has_control_chars(ch)
                        ) or 'another client'
                        shpool_mux.transition_os_window_to_taken_over(
                            boss,
                            os_wid,
                            meta['host'],
                            meta['ws_id'],
                            meta.get('ws_name') or meta['ws_id'],
                            clean_owner,
                            shpool_state,
                        )
                        _mark_all_tab_bars_dirty(boss)
            return

        if key in ('remote_cwd', 'tab_name', 'pin_icon'):
            schedule_workspace_save(boss, _os_window_id_for_window(window), shpool_state.window_session_name(window) or None)
            _mark_all_tab_bars_dirty(boss)

    if key == 'agent_status' and isinstance(val, str):
        status = val.strip()
        if status in ('done', 'needs_input', 'error'):
            if _in_shpool_attach_grace(window):
                _clear_window_stale_alerts(boss, window)
                if status in ('done', 'error'):
                    with suppress(Exception):
                        window.set_user_var('agent_status', 'idle')
            elif not getattr(window, 'is_focused', False):
                ctx = telemetry.detect_remote_context(window)
                label = f"{ctx['host']}:{ctx['session']}" if ctx['host'] and ctx['session'] else (ctx['host'] or 'local')
                msg = {'needs_input': 'Needs input', 'error': 'Error'}.get(status, 'Done')
                telemetry.record_notification(window.id, f'{msg} ({label})', '', kind=status)
            elif status == 'done':
                with suppress(Exception):
                    window.set_user_var('agent_status', 'idle')
        elif status in ('', 'idle', 'running'):
            _clear_window_stale_alerts(boss, window)
        _mark_all_tab_bars_dirty(boss)
        return

    if key == 'notify_msg' and isinstance(val, str):
        text = val.strip()
        if text:
            telemetry.record_notification(window.id, text, '', kind='user_var')
        else:
            telemetry.clear_notification(window.id)
        _mark_all_tab_bars_dirty(boss)
        return

    if mux_plugins.dispatch_lifecycle('on_set_user_var', boss, window, data):
        _mark_all_tab_bars_dirty(boss)


def on_focus_change(boss: Boss, window: Window, data: dict[str, Any]) -> None:
    if not data.get('focused'):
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
    ctx = telemetry.detect_remote_context(window)
    if mux_config.feature_enabled('telemetry', True) and ctx['host']:
        telemetry.register_poll_hosts(_active_remote_hosts(boss))
        if telemetry.get_host_telemetry(ctx['host']) is None:
            telemetry.request_telemetry_poll()
    if mux_plugins.dispatch_lifecycle('on_focus_change', boss, window, data):
        dirty = True
    if dirty:
        _mark_all_tab_bars_dirty(boss)
    else:
        with suppress(Exception):
            boss.refresh_active_tab_bar()


def on_close(boss: Boss, window: Window, data: dict[str, Any]) -> None:
    # Capture workspace metadata BEFORE unregistering pane identity
    os_wid = _os_window_id_for_window(window)
    meta = shpool_state.get_workspace_for_window(window) if mux_config.feature_enabled('workspaces', True) else None
    was_placeholder = registry.is_placeholder_window(window)
    registry.unregister_pane(getattr(window, 'id', None))

    with suppress(Exception):
        ctl_server.notify_window_closed(window)
    if telemetry.clear_notification(window.id):
        _mark_all_tab_bars_dirty(boss)
    with suppress(Exception):
        telemetry.sync_all_tab_bars(boss)

    if mux_config.feature_enabled('session_prefill', True):
        with suppress(Exception):
            mux_session_prefill.on_close(boss, window, data)

    mux_plugins.dispatch_lifecycle('on_close', boss, window, data)

    if not mux_config.feature_enabled('workspaces', True):
        return
    if os_wid is None or not meta:
        return
    sname = meta.get('session_name') or shpool_state.make_kitty_session_name(meta['host'], meta['ws_id'])
    if meta.get('detached') or meta.get('detaching'):
        if os_wid not in boss.os_window_map:
            shpool_state.unregister_os_window_workspace(os_wid, sname)
        return

    if was_placeholder:
        if os_wid not in boss.os_window_map:
            shpool_state.unregister_os_window_workspace(os_wid, sname)
        return

    tm = boss.os_window_map.get(os_wid)
    remaining = 0
    if tm is not None:
        for t in getattr(tm, 'tabs', ()):
            for w in getattr(t, 'windows', ()):
                if w.id == window.id or getattr(w, 'destroyed', False):
                    continue
                if shpool_state.window_session_name(w) != sname:
                    continue
                wuv = getattr(w, 'user_vars', None) or {}
                if wuv.get('shpool_reattach_placeholder') == '1':
                    continue
                remaining += 1

    host = meta['host']
    ws_id = meta['ws_id']
    client_id = meta['client_id']

    if remaining == 0:
        _cancel_ws_save_timer(os_wid, sname)
        _WS_LAST_SAVED_SIG.pop((os_wid, sname), None)
        shpool_state.unregister_os_window_workspace(os_wid, sname)

        def _check_and_delete() -> None:
            shpool_mux.delete_workspace_if_owner(host, ws_id, client_id)

        threading.Thread(target=_check_and_delete, name=f'kitty-mux-ws-cleanup-{ws_id}', daemon=True).start()
        return

    schedule_workspace_save(boss, os_wid, sname)
