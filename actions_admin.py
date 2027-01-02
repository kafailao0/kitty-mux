"""Admin, panel-toggle, SSH-reset, copy-mode, link-picker, and reload kitten actions (S-1)."""

from __future__ import annotations

from contextlib import suppress
import importlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from typing import Any

from . import actions_common as common
from . import config as mux_config
from . import ctl_server
from . import link_picker as mux_link_picker
from . import mainthread
from . import manifest
from . import open_url as mux_open_url
from . import panel_proto
from . import paths
from . import plugins as mux_plugins
from . import registry
from . import session_prefill as mux_session_prefill
from . import ssh_util
from . import state as shpool_state
from . import telemetry
from . import theme as mux_theme

# Reload order for reload_config (S-1): dependency order (telemetry reloads safely via _reload_telemetry_module).
RELOAD_MODULES: tuple[str, ...] = (
    'kitty_mux.paths',
    'kitty_mux.config',
    'kitty_mux.json_store',
    'kitty_mux.var_schema',
    'kitty_mux.kmux_ctl',
    'kitty_mux.ssh_util',
    'kitty_mux.zmx',
    'kitty_mux.mux_proto',
    'kitty_mux.mux_bridge',
    'kitty_mux.tui_term',
    'kitty_mux.mainthread',
    'kitty_mux.registry',
    'kitty_mux.remote_context',
    'kitty_mux.manifest',
    'kitty_mux.tab_model',
    'kitty_mux.state',
    'kitty_mux.session_prefill',
    'kitty_mux.open_url',
    'kitty_mux.plugins',
    'kitty_mux.theme',
    'kitty_mux.link_picker',
    'kitty_mux.ws_sync',
    'kitty_mux.mux',
    'kitty_mux.panel_proto',
    'kitty_mux.tunnels',
    'kitty_mux.ctl_server',
    'kitty_mux.kmux_tree',
    'kitty_mux.kmux_render',
    'kitty_mux.tab_bar_helper',
    'kitty_mux.tab_bar',
    'kitty_mux.actions_common',
    'kitty_mux.actions_nav',
    'kitty_mux.actions_transfer',
    'kitty_mux.actions_workspace',
    'kitty_mux.actions_agent',
    'kitty_mux.watcher',
    'kitty_mux.actions_admin',
)


def _log_error(msg: str) -> None:
    try:
        from kitty.utils import log_error
        log_error(msg)
    except Exception:
        sys.stderr.write(msg + '\n')


def _kitty_config_dir() -> str:
    with suppress(Exception):
        from kitty.constants import config_dir
        return config_dir
    return os.path.expanduser('~/.config/kitty')


def handle_hotkeys(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    panel_proto.open_hotkeys_panel(
        boss,
        window=window or getattr(boss, 'active_window', None),
        config_dir=_kitty_config_dir(),
    )


def handle_pick(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    os_wid_cur = getattr(boss.active_tab_manager, 'os_window_id', None)
    ws_meta = shpool_state.get_active_workspace_for_os_window(boss, os_wid_cur)
    if ws_meta is None and os_wid_cur is not None:
        in_win = shpool_state.get_workspaces_in_os_window(os_wid_cur)
        if len(in_win) == 1:
            ws_meta = in_win[0]
    ctx = shpool_state.detect_remote_context(window)
    pick_host = (ws_meta.get('host') if ws_meta else None) or ctx['host'] or ''
    panel_proto.open_sp_panel(boss, window, panel_mode='tree', pick_host=pick_host, config_dir=_kitty_config_dir())


def _reload_telemetry_module() -> None:
    """Safely stop the old poller thread, reload `kitty_mux.telemetry`, and restore state."""
    tmod = sys.modules.get('kitty_mux.telemetry')
    if tmod is None:
        return
    saved_state: dict[str, Any] | None = None
    with suppress(Exception):
        if hasattr(tmod, 'export_reload_state'):
            saved_state = tmod.export_reload_state()
        else:
            with tmod._LOCK:
                saved_state = {
                    'poll_hosts': set(tmod._POLL_HOSTS),
                    'notifications': {k: dict(v) for k, v in tmod._NOTIFICATIONS.items()},
                    'tab_bar_overrides': dict(tmod._TAB_BAR_OVERRIDES),
                    'telemetry': {k: dict(v) for k, v in tmod._TELEMETRY.items()},
                    'sticky_host_meta': {
                        k: dict(v) for k, v in (getattr(tmod, '_STICKY_HOST_META', {}) or {}).items()
                        if isinstance(v, dict)
                    },
                    'attach_grace_ts': dict(getattr(tmod, '_ATTACH_GRACE_TS', {}) or {}),
                    'active_grace_wids': set(getattr(tmod, '_ACTIVE_GRACE_WIDS', set()) or set()),
                    'version': int(getattr(tmod, '_TELEMETRY_VERSION', 0) or 0),
                }
        old_stop = getattr(tmod, '_STOP_EVENT', None)
        old_poll = getattr(tmod, '_POLL_EVENT', None)
        if old_stop is not None:
            old_stop.set()
        if old_poll is not None:
            old_poll.set()
        old_thr = getattr(tmod, '_POLLER_THREAD', None)
        if old_thr is not None and old_thr.is_alive():
            old_thr.join(timeout=0.3)
    try:
        tmod = importlib.reload(tmod)
        if hasattr(tmod, 'import_reload_state'):
            saved_hosts = tmod.import_reload_state(saved_state)
        else:
            st = saved_state or {}
            saved_hosts = set(st.get('poll_hosts') or ())
            with tmod._LOCK:
                tmod._NOTIFICATIONS.update(st.get('notifications') or {})
                tmod._TAB_BAR_OVERRIDES.update(st.get('tab_bar_overrides') or {})
                tmod._TELEMETRY.update(st.get('telemetry') or {})
                if hasattr(tmod, '_ATTACH_GRACE_TS'):
                    tmod._ATTACH_GRACE_TS.update(st.get('attach_grace_ts') or {})
                if hasattr(tmod, '_ACTIVE_GRACE_WIDS'):
                    tmod._ACTIVE_GRACE_WIDS.update(st.get('active_grace_wids') or set())
                tmod._TELEMETRY_VERSION = int(st.get('version') or 0) + 1
        tmod.register_poll_hosts(saved_hosts)
        tmod.request_telemetry_poll()
    except Exception as err:
        _log_error(f'kitty_mux reload kitty_mux.telemetry failed: {err}')


def _reload_watcher_module(boss: Any) -> None:
    """Safely reload `kitty_mux.watcher`, preserve timer/status state, refresh GlobalWatchers & notification hook (P1-12)."""
    wmod = sys.modules.get('kitty_mux.watcher')
    saved_timer = False
    saved_tver = -1
    saved_pver = -1
    saved_prog_status: dict[int, tuple[str, str, str]] = {}
    saved_reported_cwd: dict[int, str] = {}
    if wmod is not None:
        saved_timer = bool(getattr(wmod, '_TIMER_STARTED', False))
        saved_tver = int(getattr(wmod, '_LAST_SEEN_TELEMETRY_VERSION', -1))
        saved_pver = int(getattr(wmod, '_LAST_SEEN_PLUGIN_DIRTY_VERSION', -1))
        saved_prog_status.update(dict(getattr(wmod, '_LAST_PROGRAM_STATUS', None) or {}))
        saved_reported_cwd.update(dict(getattr(wmod, '_LAST_REPORTED_CWD', None) or {}))

    # Capture live state from Kitty's runpy-loaded watcher globals before popping it.
    w_path = os.path.realpath(os.path.join(os.path.dirname(os.path.realpath(__file__)), 'watcher.py'))
    with suppress(Exception):
        import kitty.launch as _kl
        wm = getattr(_kl, 'watcher_modules', None)
        if isinstance(wm, dict):
            for k, mod_obj in list(wm.items()):
                if os.path.realpath(str(k)) == w_path:
                    g = mod_obj if isinstance(mod_obj, dict) else getattr(mod_obj, '__dict__', None)
                    if isinstance(g, dict):
                        saved_prog_status.update(dict(g.get('_LAST_PROGRAM_STATUS') or {}))
                        saved_reported_cwd.update(dict(g.get('_LAST_REPORTED_CWD') or {}))

    if wmod is not None:
        try:
            wmod = importlib.reload(wmod)
            wmod._TIMER_STARTED = saved_timer or bool(getattr(boss, '_kitty_mux_watcher_timer_started', False))
            wmod._LAST_SEEN_TELEMETRY_VERSION = saved_tver
            wmod._LAST_SEEN_PLUGIN_DIRTY_VERSION = saved_pver
            if hasattr(wmod, '_LAST_PROGRAM_STATUS'):
                wmod._LAST_PROGRAM_STATUS.update(saved_prog_status)
            if hasattr(wmod, '_LAST_REPORTED_CWD'):
                wmod._LAST_REPORTED_CWD.update(saved_reported_cwd)
            if hasattr(wmod, '_seed_program_status_cache'):
                wmod._seed_program_status_cache(boss)
        except Exception as err:
            _log_error(f'kitty_mux reload kitty_mux.watcher failed: {err}')

    # Invalidate Kitty's cached runpy watcher globals and GlobalWatchers instance so
    # both existing and future windows dispatch to the newly loaded watcher code.
    old_ans = None
    new_ans = None
    with suppress(Exception):
        import kitty.launch as _kl
        import kitty.window as _kw
        wm = getattr(_kl, 'watcher_modules', None)
        if isinstance(wm, dict):
            for k in list(wm.keys()):
                if os.path.realpath(str(k)) == w_path:
                    wm.pop(k, None)
        gw = getattr(_kw, 'global_watchers', None)
        if gw is not None:
            old_ans = getattr(gw, 'ans', None)
            gw.options_spec = None
            new_ans = gw()
        if isinstance(wm, dict):
            for k, mod_obj in list(wm.items()):
                if os.path.realpath(str(k)) == w_path:
                    g = mod_obj if isinstance(mod_obj, dict) else getattr(mod_obj, '__dict__', None)
                    if isinstance(g, dict):
                        if isinstance(g.get('_LAST_PROGRAM_STATUS'), dict):
                            g['_LAST_PROGRAM_STATUS'].update(saved_prog_status)
                        if isinstance(g.get('_LAST_REPORTED_CWD'), dict):
                            g['_LAST_REPORTED_CWD'].update(saved_reported_cwd)
                        seed_fn = g.get('_seed_program_status_cache')
                        if callable(seed_fn):
                            seed_fn(boss)
    def _is_this_watcher_fn(fn: Any) -> bool:
        code = getattr(fn, '__code__', None)
        fname = getattr(code, 'co_filename', None)
        if not isinstance(fname, str) or not fname:
            return False
        with suppress(OSError):
            return os.path.realpath(fname) == w_path
        return False

    if new_ans is not None and boss is not None:
        new_dict = getattr(new_ans, '__dict__', None)
        for w in list(getattr(boss, 'all_windows', ()) or ()):
            ww = getattr(w, 'watchers', None)
            if old_ans is not None and new_ans is not old_ans and ww is old_ans:
                with suppress(Exception):
                    w.watchers = new_ans
                continue
            # Kitty's Window.__init__ stores global_watchers().copy() per window, so also
            # refresh callbacks from watcher.py in place (preserving other per-window watchers).
            ww_dict = getattr(ww, '__dict__', None)
            if not (isinstance(ww_dict, dict) and isinstance(new_dict, dict)):
                continue
            has_ours = any(
                isinstance(vals, list) and any(_is_this_watcher_fn(fn) for fn in vals)
                for vals in ww_dict.values()
            )
            if not has_ours:
                continue
            for attr, new_vals in new_dict.items():
                if not attr.startswith('on_') or not isinstance(new_vals, list):
                    continue
                cur_vals = ww_dict.get(attr)
                if not isinstance(cur_vals, list):
                    continue
                kept = [fn for fn in cur_vals if not _is_this_watcher_fn(fn)]
                for fn in new_vals:
                    if _is_this_watcher_fn(fn) and fn not in kept:
                        kept.append(fn)
                cur_vals[:] = kept

    if wmod is None:
        with suppress(ImportError):
            from . import watcher as wmod
    if wmod is not None and boss is not None and hasattr(wmod, '_hook_notification_manager'):
        try:
            wmod._hook_notification_manager(boss, force=True)
        except Exception as err:
            _log_error(f'kitty_mux reload watcher notification hook failed: {err}')


def handle_reload_config(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    with suppress(Exception):
        mux_config.reload_config()
    for mod_name in RELOAD_MODULES:
        if mod_name == 'kitty_mux.watcher':
            _reload_watcher_module(boss)
            continue
        if mod_name in sys.modules:
            try:
                importlib.reload(sys.modules[mod_name])
            except Exception as err:
                _log_error(f'kitty_mux reload {mod_name} failed: {err}')
        if mod_name == 'kitty_mux.state':
            _reload_telemetry_module()
    with suppress(Exception):
        mainthread.rebind_timer_on_main()
    with suppress(Exception):
        ssh_util.clear_ssh_bin_cache()
        telemetry.SSH_BIN = ssh_util.get_ssh_bin(force=True)
    try:
        mux_open_url.install_open_url_hook(boss)
    except Exception as err:
        _log_error(f'kitty_mux reload open_url hook failed: {err}')
    try:
        mux_theme.install_config_reload_hook(boss)
    except Exception as err:
        _log_error(f'kitty_mux reload theme config hook failed: {err}')
    try:
        mux_plugins.reload_plugins(boss)
    except Exception as err:
        _log_error(f'kitty_mux reload plugins failed: {err}')
    with suppress(Exception):
        from kitty.tab_bar import clear_caches as clear_tab_bar_caches
        clear_tab_bar_caches()
    boss.load_config_file()
    with suppress(Exception):
        from . import watcher as mux_watcher
        mux_theme.sync_on_load(boss, hosts=mux_watcher._active_remote_hosts(boss))
    for tm in boss.all_tab_managers:
        local_session_name = ''
        for t in getattr(tm, 'tabs', ()):
            for w in getattr(t, 'windows', ()):
                if getattr(w, 'destroyed', False):
                    continue
                ident = registry.resolve_pane_identity(w) or {}
                if not (ident.get('host') and ident.get('ws_id')):
                    cur_sn = (getattr(w, 'created_in_session_name', None) or '').strip()
                    if cur_sn and not local_session_name:
                        local_session_name = cur_sn
        for t in getattr(tm, 'tabs', ()):
            for w in getattr(t, 'windows', ()):
                if getattr(w, 'destroyed', False):
                    continue
                ident = registry.resolve_pane_identity(w) or {}
                is_ws = bool(ident.get('host') and ident.get('ws_id'))
                if not (getattr(w, 'created_in_session_name', None) or '').strip():
                    p_sname = shpool_state.window_session_name(w) if is_ws else local_session_name
                    if p_sname:
                        with suppress(Exception):
                            w.created_in_session_name = p_sname
        with suppress(Exception):
            tm.mark_tab_bar_dirty()
    with suppress(Exception):
        shpool_state.sync_tab_bar_filter(boss)
    with suppress(Exception):
        registry.prune_dead_panes(boss)
        registry.flush_registry_snapshot(force=True)
    with suppress(Exception):
        ctl_server.sync_servers_for_boss(boss)
    if sys.platform == 'darwin':
        with suppress(Exception):
            hk_paths = paths.panel_paths('hotkeys', os.getpid())
            if not os.path.exists(hk_paths['visible']):
                panel_proto.close_panel_if_live('hotkeys', os.getpid())
        with suppress(Exception):
            from kitty.fast_data_types import add_timer
            cfg_d = _kitty_config_dir()
            add_timer(lambda _tid: panel_proto.prewarm_sp_panel(boss, config_dir=cfg_d, replace_stale=True), 0.25, False)


def handle_save_session(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    mux_session_prefill.save_session_action(boss, target_window_id)


def handle_reconnect_host(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    win = window or boss.active_window
    ctx = shpool_state.detect_remote_context(win)
    ws_meta = shpool_state.get_workspace_for_window(win) if win is not None else None
    host = (args[2].strip() if len(args) > 2 and args[2].strip() else '') or (
        (ws_meta.get('host') if ws_meta else None) or ctx.get('host') or ''
    )
    if host and not shpool_state.is_local_host(host):
        mux_plugins.trigger_reconnect_host(boss, host, win)
    else:
        common.notify(boss, target_window_id, 'Reconnect Host', 'Active pane is not a remote host')


def handle_reset_ssh(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    raw_arg = args[2].strip() if len(args) > 2 and args[2] else ''
    reset_all = raw_arg.lower() in ('all', '--all')
    target_host = ''

    if not reset_all:
        if raw_arg and not telemetry.is_local_host(raw_arg):
            target_host = raw_arg
        elif not raw_arg:
            win = window or boss.active_window
            if win is not None:
                ws_meta = shpool_state.get_workspace_for_window(win)
                ctx = telemetry.detect_remote_context(win)
                cand = (ws_meta.get('host') if ws_meta else None) or ctx.get('host') or ''
                if cand and not telemetry.is_local_host(cand):
                    target_host = cand
        if not target_host:
            reset_all = True

    if reset_all:
        with suppress(Exception):
            boss.close_shared_ssh_connections()
        hosts = {
            ctx['host']
            for w in boss.all_windows
            for ctx in (telemetry.detect_remote_context(w),)
            if ctx['host'] and not telemetry.is_local_host(ctx['host'])
        }
        disp_scope = ''
    else:
        hosts = {target_host}
        disp_scope = mux_config.display_host_alias(target_host)

    def _on_reset_done(closed: Any, err: BaseException | None) -> None:
        title_suffix = f' ({disp_scope})' if disp_scope else ''
        if err is not None:
            common.notify(boss, target_window_id, f'SSH ControlMaster reset failed{title_suffix}', str(err))
        else:
            if closed:
                summary = ', '.join(mux_config.display_host_alias(h) for h in closed)
            else:
                summary = 'no active socket' if disp_scope else 'no active sockets'
            common.notify(boss, target_window_id, f'SSH ControlMaster reset{title_suffix}', f'Cleared: {summary}')
        for tm in boss.all_tab_managers:
            with suppress(Exception):
                tm.mark_tab_bar_dirty()
        with suppress(Exception):
            shpool_state.sync_tab_bar_filter(boss)
        with suppress(Exception):
            ctl_server.sync_servers_for_boss(boss)

    mainthread.run_async(
        lambda: telemetry.reset_ssh_control_masters(hosts, include_all_config_hosts=reset_all),
        _on_reset_done,
        name='kitty-mux-reset-ssh',
    )


def handle_toggle_bar(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    try:
        tm = boss.active_tab_manager
        if tm is None:
            return
        active_tab = getattr(tm, 'active_tab', None) or tab
        new_hidden = not bool(getattr(tm, 'tab_bar_hidden', False))
        if active_tab is not None and getattr(active_tab, 'id', None) is not None:
            auto_hidden = any(
                telemetry.is_window_auto_hide_bar(w)
                for w in (getattr(active_tab, 'windows', None) or ())
            )
            telemetry.set_tab_bar_override(active_tab.id, None if new_hidden == auto_hidden else new_hidden)
        telemetry.apply_tab_bar_visibility_for_tm(tm, new_hidden)
    except Exception as err:
        _log_error(f'kitty_mux toggle_bar failed: {err}')


def _build_link_picker_local_script(
    eff_cmd: str,
    sess: str,
    *,
    ws_id: str = '',
    caller_wid: int | None = None,
) -> str:
    parts = [
        'export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"',
        f'export KMUX_MANAGED=1 ZMX_SESSION={shlex.quote(sess)}',
    ]
    if ws_id:
        parts.append(f'export KMUX_WS_ID={shlex.quote(ws_id)}')
    if caller_wid is not None:
        parts.append(f'export KMUX_CALLER_WID={int(caller_wid)}')
    parts.append(eff_cmd)
    return '; '.join(parts)


def _build_link_picker_remote_script(
    eff_cmd: str,
    sess: str,
    *,
    ws_id: str = '',
    caller_wid: int | None = None,
) -> str:
    parts = [
        'export PATH="$HOME/.local/bin:/usr/local/bin:$PATH"',
        'export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"',
        (
            'if [ -z "${KMUX_CTL_SOCK:-}" ]; then '
            'if [ -S "$HOME/.local/state/kitty-mux/ctl/kmux-ctl.sock" ]; then '
            'export KMUX_CTL_SOCK="$HOME/.local/state/kitty-mux/ctl/kmux-ctl.sock"; '
            'else export KMUX_CTL_SOCK="$XDG_RUNTIME_DIR/kmux-ctl.sock"; fi; fi'
        ),
        f'export KMUX_MANAGED=1 ZMX_SESSION={shlex.quote(sess)}',
    ]
    if ws_id:
        parts.append(f'export KMUX_WS_ID={shlex.quote(ws_id)}')
    if caller_wid is not None:
        parts.append(f'export KMUX_CALLER_WID={int(caller_wid)}')
    parts.append(eff_cmd)
    return '; '.join(parts)


def _capture_window_visual_screen(win: Any) -> tuple[str, bool, int, int]:
    """Capture visible viewport ANSI+OSC 8 text and `(used_wrap_markers, cols, rows)`."""
    if win is None:
        return ('', False, 0, 0)
    as_text_fn = getattr(win, 'as_text', None)
    if not callable(as_text_fn):
        return ('', False, 0, 0)
    screen = getattr(win, 'screen', None)
    cols = int(getattr(screen, 'columns', 0) or 0) if screen is not None else 0
    rows = int(getattr(screen, 'lines', 0) or 0) if screen is not None else 0
    try:
        raw = as_text_fn(as_ansi=True, add_history=False, add_wrap_markers=True) or ''
        return (str(raw), True, cols, rows)
    except TypeError:
        pass
    except Exception:
        return ('', False, cols, rows)
    try:
        raw = as_text_fn(as_ansi=True, add_history=False) or ''
        return (str(raw), False, cols, rows)
    except Exception:
        return ('', False, cols, rows)


def launch_builtin_link_picker(
    boss: Any,
    window: Any,
    tab: Any,
    *,
    host: str = 'local',
    cwd: str = '.',
    centered: bool = False,
    initial_mode: str = '',
    state_file: str = '',
) -> Any:
    """Launch the built-in client-side Python Vimium link picker overlay for `window`."""
    win = window or getattr(boss, 'active_window', None)
    if win is None:
        return None
    win_id_raw = getattr(win, 'id', None)
    win_id = int(win_id_raw) if isinstance(win_id_raw, int) and not isinstance(win_id_raw, bool) else None

    target_tab = tab
    if target_tab is None:
        tref = getattr(win, 'tabref', None)
        if callable(tref):
            with suppress(Exception):
                target_tab = tref()
    if target_tab is None:
        tm = getattr(boss, 'active_tab_manager', None)
        target_tab = getattr(tm, 'active_tab', None) if tm is not None else None

    state_d = paths.ensure_state_dir()
    eff_state_path = (state_file or '').strip()
    created_state_file = False
    use_centered = bool(centered)

    if not eff_state_path:
        raw_text, used_wrap_markers, cols, rows = _capture_window_visual_screen(win)
        plain_lines, links, occurrences = mux_link_picker.extract_positioned_links(
            raw_text,
            pane_width=(cols if cols > 0 else None),
            wrap_markers=used_wrap_markers,
            cwd=cwd or '.',
        )
        if not links:
            with suppress(Exception):
                from . import tab_bar
                tab_bar.show_transient_pill('󰌹 No links on screen', color='overlay0', duration=1.5, boss=boss)
            return None

        eff_mode = initial_mode or (mux_link_picker.MODE_HINTS if occurrences else mux_link_picker.MODE_LIST)
        if (not occurrences) and cols > 0 and rows > 0 and mux_link_picker.is_viewport_too_small_for_modal(cols, rows):
            use_centered = True

        state = mux_link_picker.LinkPickerState(
            cwd=cwd or '.',
            host=host or 'local',
            plain_lines=plain_lines,
            links=links,
            occurrences=occurrences,
            initial_mode=eff_mode,
        )
        try:
            s_fd, eff_state_path = tempfile.mkstemp(prefix='.link-picker-state-', suffix='.json', dir=state_d)
            with os.fdopen(s_fd, 'w', encoding='utf-8') as sf:
                json.dump(state.to_dict(), sf)
            with suppress(OSError):
                os.chmod(eff_state_path, 0o600)
            created_state_file = True
        except Exception as err:
            if eff_state_path:
                with suppress(OSError):
                    os.unlink(eff_state_path)
            _log_error(f'kitty_mux builtin link_picker state write failed: {err}')
            return None

    action_path = ''
    try:
        a_fd, action_path = tempfile.mkstemp(prefix='.link-picker-act-', suffix='.json', dir=state_d)
        os.close(a_fd)
        with suppress(OSError):
            os.chmod(action_path, 0o600)
    except Exception as err:
        _log_error(f'kitty_mux builtin link_picker action file failed: {err}')
        action_path = ''

    os_wid = shpool_state.os_window_id_for_window(win)
    use_os_panel = False
    launch_args: list[str] = []
    if use_centered and hasattr(ctl_server, '_can_use_os_panel') and ctl_server._can_use_os_panel():
        use_os_panel = True
        launch_args.extend(ctl_server._build_overlay_panel_launch_args(boss, win, os_wid, {}))
    else:
        launch_args.extend([
            '--type=overlay-main' if use_centered else '--type=overlay',
            '--var=kmux_aux_pane=1',
        ])
        if win_id is not None and not use_centered:
            launch_args.append(f'--next-to=id:{win_id}')

    launch_args.extend([
        '--title=Links',
        '--var=kmux_aux_role=link_picker',
        f'--var=kmux_ctl_host={host or "local"}',
        f'--var=kmux_lp_host={host or "local"}',
        f'--var=kmux_lp_cwd={cwd or "."}',
        f'--var=kmux_lp_state={eff_state_path}',
    ])
    if win_id is not None:
        launch_args.append(f'--var=kmux_lp_source={win_id}')
    if action_path:
        launch_args.append(f'--var=kmux_lp_action={action_path}')

    launch_args.extend([
        common.PYTHON_BIN,
        common.LINK_PICKER_SCRIPT,
        '--state-file', eff_state_path,
    ])
    if action_path:
        launch_args.extend(['--action-file', action_path])
    if initial_mode:
        launch_args.extend(['--mode', initial_mode])
    if not use_centered:
        launch_args.append('--can-relaunch-centered')

    try:
        new_win = ctl_server._invoke_kitty_launch(
            boss,
            launch_args,
            op='overlay',
            target_tab=target_tab,
            orig_win=win,
            use_os_panel=use_os_panel,
        )
    except Exception as err:
        if created_state_file and eff_state_path:
            with suppress(OSError):
                os.unlink(eff_state_path)
        if action_path:
            with suppress(OSError):
                os.unlink(action_path)
        _log_error(f'kitty_mux builtin link_picker launch failed: {err}')
        return None

    if new_win is not None:
        n_wid = getattr(new_win, 'id', None)
        if n_wid is not None:
            registry.register_pane(
                n_wid,
                host=host or 'local',
                session='',
                ctl_host=host or 'local',
                aux=True,
            )
        if not use_os_panel:
            tab_session = shpool_state.tab_session_name(target_tab) if target_tab is not None else ''
            if tab_session:
                with suppress(Exception):
                    new_win.created_in_session_name = tab_session
    else:
        if created_state_file and eff_state_path:
            with suppress(OSError):
                os.unlink(eff_state_path)
        if action_path:
            with suppress(OSError):
                os.unlink(action_path)
    return new_win


def _fallback_link_picker(
    boss: Any,
    window: Any = None,
    tab: Any = None,
    *,
    host: str = 'local',
    cwd: str = '.',
) -> None:
    fb = mux_config.get_link_picker_fallback()
    if fb == 'builtin':
        launch_builtin_link_picker(boss, window, tab, host=host, cwd=cwd)
    elif fb == 'hints':
        with suppress(Exception):
            boss.kitten('hints')


def handle_link_picker(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    win = window or boss.active_window
    if win is not None:
        uv = getattr(win, 'user_vars', None) or {}
        if uv.get('kmux_aux_role') == 'link_picker':
            return

    ctx = shpool_state.detect_remote_context(win)
    ws_meta = shpool_state.get_workspace_for_window(win) if win is not None else None
    host = (ws_meta.get('host') if ws_meta else None) or ctx.get('host') or 'local'
    ws_id = str((ws_meta.get('ws_id') if ws_meta else '') or '').strip()
    sess = (ctx.get('session') or '').strip()
    cwd = (telemetry.resolve_window_cwd(win, ctx=ctx, host=host) or '').strip()
    win_id_raw = getattr(win, 'id', None) if win is not None else None
    win_id = int(win_id_raw) if isinstance(win_id_raw, int) and not isinstance(win_id_raw, bool) else None

    cmd_tmpl = mux_config.resolve_link_picker_command(host)
    if not cmd_tmpl:
        _fallback_link_picker(boss, win, tab, host=host, cwd=cwd)
        return
    if cmd_tmpl.strip().lower() == 'builtin':
        launch_builtin_link_picker(boss, win, tab, host=host, cwd=cwd)
        return

    lp_mode = mux_config.resolve_link_picker_mode(host)
    if lp_mode == 'overlay' and not sess and '{session}' in cmd_tmpl:
        _fallback_link_picker(boss, win, tab, host=host, cwd=cwd)
        return

    eff_cmd = re.sub(r'(^|\s)~/', r'\1$HOME/', cmd_tmpl)
    lp_vals = {'session': shlex.quote(sess), 'cwd': shlex.quote(cwd or '.'), 'host': shlex.quote(host)}
    eff_cmd = re.sub(r'\{(session|cwd|host)\}', lambda m: lp_vals[m.group(1)], eff_cmd)

    if lp_mode == 'overlay':
        target_tab = tab
        if target_tab is None and win is not None:
            tref = getattr(win, 'tabref', None)
            if callable(tref):
                with suppress(Exception):
                    target_tab = tref()
        if target_tab is None:
            tm = getattr(boss, 'active_tab_manager', None)
            target_tab = getattr(tm, 'active_tab', None) if tm is not None else None

        launch_args: list[str] = [
            '--type=overlay',
            '--var=kmux_aux_pane=1',
            '--var=kmux_aux_role=link_picker',
            f'--var=kmux_ctl_host={host}',
        ]
        if win_id is not None:
            launch_args.append(f'--next-to=id:{win_id}')

        if shpool_state.is_local_host(host):
            local_script = _build_link_picker_local_script(
                eff_cmd, sess, ws_id=ws_id, caller_wid=win_id,
            )
            launch_args.extend(['sh', '-c', local_script])
        else:
            if not ssh_util.is_valid_host(host):
                return
            remote_script = _build_link_picker_remote_script(
                eff_cmd, sess, ws_id=ws_id, caller_wid=win_id,
            )
            launch_args.extend(
                ssh_util.ssh_argv(
                    host,
                    remote_script,
                    force_tty=True,
                    batch_mode=True,
                    connect_timeout=4,
                    options=('-q',),
                )
            )

        with suppress(Exception):
            new_win = ctl_server._invoke_kitty_launch(
                boss,
                launch_args,
                op='overlay',
                target_tab=target_tab,
                orig_win=win,
                use_os_panel=False,
            )
            if new_win is not None:
                n_wid = getattr(new_win, 'id', None)
                if n_wid is not None:
                    registry.register_pane(
                        n_wid,
                        host=host,
                        session='',
                        ctl_host=host,
                    )
                tab_session = shpool_state.tab_session_name(target_tab) if target_tab is not None else ''
                if tab_session:
                    with suppress(Exception):
                        new_win.created_in_session_name = tab_session
        return

    if shpool_state.is_local_host(host):
        local_script = _build_link_picker_local_script(
            eff_cmd, sess, ws_id=ws_id, caller_wid=win_id,
        )
        with suppress(Exception):
            subprocess.Popen(
                ['sh', '-c', local_script],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        return

    if not ssh_util.is_valid_host(host):
        return
    remote_script = _build_link_picker_remote_script(
        eff_cmd, sess, ws_id=ws_id, caller_wid=win_id,
    )
    with suppress(Exception):
        ssh_cmd = ssh_util.ssh_argv(
            host, remote_script, stdin_null=True, disable_tty=True, batch_mode=True, connect_timeout=4
        )
        subprocess.Popen(
            ssh_cmd,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )


def handle_popup_shell(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    ctx = telemetry.detect_remote_context(window)
    if not ctx['host'] or telemetry.is_local_host(ctx['host']) or not ssh_util.is_valid_host(ctx['host']):
        boss.launch('--type=overlay', '--cwd=current')
        return
    host = ssh_util.validate_host(ctx['host'])
    clean_cwd = manifest.sanitize_cwd(telemetry.resolve_window_cwd(window, ctx=ctx, host=host))
    use_mux = (mux_config.resolve_transport(host) == 'mux' and os.path.isfile(manifest.MUX_ATTACH_SCRIPT))
    attach_script = manifest.MUX_ATTACH_SCRIPT if use_mux else common.SHPOOL_SSH_SCRIPT
    launch_args = ['--type=overlay', common.PYTHON_BIN, attach_script, '--auto']
    if clean_cwd:
        launch_args.append(f'--dir={clean_cwd}')
    launch_args.extend(['--', host])
    boss.launch(*launch_args)


def handle_copy_mode(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    action = args[1]
    if window is None:
        return
    cur_cmd = list(getattr(getattr(window, 'child', None), 'cmdline', ()) or ())
    if any(os.path.basename(tok) == 'copy_mode.py' for tok in cur_cmd):
        if action == 'copy_mode':
            with suppress(Exception):
                if hasattr(boss, 'close_windows_no_confirm'):
                    boss.close_windows_no_confirm([window])
                elif hasattr(boss, 'mark_window_for_close'):
                    boss.mark_window_for_close(window)
                else:
                    boss.close_window_no_confirm(window)
        else:
            with suppress(Exception):
                window.write_to_child('/')
        return
    try:
        raw_text = window.as_text(as_ansi=True, add_history=True)
    except Exception as err:
        _log_error(f'kitty_mux copy_mode capture failed: {err}')
        return
    state_d = paths.ensure_state_dir()
    fd, tmp_path = tempfile.mkstemp(prefix='.copy-mode-', suffix='.ansi', dir=state_d)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(raw_text)
    except Exception as err:
        with suppress(OSError):
            os.unlink(tmp_path)
        _log_error(f'kitty_mux copy_mode write failed: {err}')
        return
    action_path = ''
    try:
        act_fd, action_path = tempfile.mkstemp(prefix='.copy-mode-act-', suffix='.json', dir=state_d)
        os.close(act_fd)
    except Exception as err:
        _log_error(f'kitty_mux copy_mode action-file create failed: {err}')
        action_path = ''
    launch_args = ['--type=overlay', '--title=Copy Mode']
    if action_path:
        launch_args.extend([
            f'--var=kmux_copy_source={window.id}',
            f'--var=kmux_copy_action={action_path}',
        ])
    launch_args.extend([common.PYTHON_BIN, common.COPY_MODE_SCRIPT])
    if action_path:
        launch_args.append(f'--action-file={action_path}')
    if action == 'copy_mode_search':
        launch_args.append('--search')
    launch_args.append(tmp_path)
    try:
        boss.launch(*launch_args)
    except Exception as err:
        with suppress(OSError):
            os.unlink(tmp_path)
        if action_path:
            with suppress(OSError):
                os.unlink(action_path)
        _log_error(f'kitty_mux copy_mode launch failed: {err}')


def _parse_font_size_spec(raw: str) -> tuple[str | None, float] | None:
    """Parse ``+2.0``, ``-2.0``, ``*1.1``, ``/1.1``, ``0``, or ``16`` for ``Boss.change_font_size``."""
    s = str(raw or '').strip()
    if not s:
        return None
    op: str | None = None
    if s[0] in ('+', '-', '*', '/'):
        op = s[0]
        s = s[1:].strip()
    try:
        amt = float(s)
    except ValueError:
        return None
    if amt < 0 or amt != amt or amt == float('inf'):
        return None
    if op == '/' and amt == 0.0:
        return None
    return (op, amt)


def handle_font_size(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    """Adjust Kitty font size and flash the new size in a 1-second tab-bar pill."""
    tokens = [str(a).strip() for a in args[2:] if str(a).strip()]
    if not tokens:
        return
    all_windows = True
    if tokens[0].lower() in ('all', 'current'):
        all_windows = tokens[0].lower() == 'all'
        tokens = tokens[1:]
    if not tokens:
        return
    parsed = _parse_font_size_spec(tokens[0])
    if parsed is None:
        return
    op, amt = parsed
    with suppress(Exception):
        boss.change_font_size(all_windows, op, amt)

    cur_size: float | None = None
    with suppress(Exception):
        from kitty import fast_data_types as fdt
        win = window or getattr(boss, 'active_window', None)
        ow_id = getattr(win, 'os_window_id', None) if win is not None else None
        if ow_id is None:
            tm = getattr(boss, 'active_tab_manager', None)
            ow_id = getattr(tm, 'os_window_id', None) if tm is not None else None
        if ow_id is not None:
            val = float(fdt.os_window_font_size(ow_id) or 0.0)
            if val > 0.0:
                cur_size = val
        if cur_size is None:
            val = float(fdt.global_font_size() or 0.0)
            if val > 0.0:
                cur_size = val
        if cur_size is None:
            cur_size = float(getattr(fdt.get_options(), 'font_size', 0.0) or 0.0)

    if cur_size is not None and cur_size > 0.0:
        with suppress(Exception):
            from . import tab_bar
            tab_bar.show_transient_pill(f'\uf031 {round(cur_size, 2):g}pt', color='blue', duration=1.0, boss=boss)


def handle_cycle_theme(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    from . import watcher as mux_watcher
    mux_theme.cycle_theme(boss, hosts=mux_watcher._active_remote_hosts(boss))


def handle_set_theme(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    raw = str(args[2]).strip().lower() if len(args) > 2 else mux_theme.AUTO
    pref = mux_theme.normalize_pref(raw, default=mux_theme.AUTO)
    quiet = '--quiet' in args[3:]
    from . import watcher as mux_watcher
    mux_theme.apply_theme(
        boss,
        pref=pref,
        apply_kitty_colors=True,
        notify=not quiet,
        hosts=mux_watcher._active_remote_hosts(boss),
        force_remote=True,
    )


HANDLERS: dict[str, Any] = {
    'hotkeys': handle_hotkeys,
    'pick': handle_pick,
    'reload_config': handle_reload_config,
    'font_size': handle_font_size,
    'cycle_theme': handle_cycle_theme,
    'set_theme': handle_set_theme,
    'save_session': handle_save_session,
    'reconnect_host': handle_reconnect_host,
    'reset_ssh': handle_reset_ssh,
    'toggle_bar': handle_toggle_bar,
    'link_picker': handle_link_picker,
    'popup_shell': handle_popup_shell,
    'copy_mode': handle_copy_mode,
    'copy_mode_search': handle_copy_mode,
}
