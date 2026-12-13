"""External plugin loader for kitty-mux (~/.config/kitty/kitty_mux.d/*.py).

Allows machine-specific extensions (such as custom tab-bar chips, async background
pollers, lifecycle hooks, custom kitten actions, and hotkeys descriptions) to live
cleanly outside the kitty-mux git repository.
"""

from __future__ import annotations

from contextlib import suppress
import glob
import importlib.util
import os
import signal
import sys
import threading
from types import ModuleType
from typing import Any
import uuid

from . import config as mux_config

INTERNAL_NOTIFICATION_ID_PREFIX = 'kmux-internal:'

_LOCK = threading.Lock()
_PLUGINS: list[ModuleType] = []
_LOADED = False
_DIRTY_VERSION = 0


def get_dirty_version() -> int:
    with _LOCK:
        return _DIRTY_VERSION


def _log_error(msg: str) -> None:
    try:
        from kitty.utils import log_error
        log_error(msg)
    except Exception:
        sys.stderr.write(msg + '\n')


def _load_plugin_file(path: str) -> ModuleType | None:
    stem = os.path.splitext(os.path.basename(path))[0]
    mod_name = f'kitty_mux_ext_{stem}'
    try:
        spec = importlib.util.spec_from_file_location(mod_name, path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        return mod
    except Exception as err:
        _log_error(f'kitty_mux: failed loading plugin {path}: {err}')
        return None


def load_plugins(force: bool = False) -> list[ModuleType]:
    """Discover and load external plugins from `~/.config/kitty/kitty_mux.d/*.py`."""
    global _PLUGINS, _LOADED
    with _LOCK:
        if _LOADED and not force:
            return list(_PLUGINS)

    plugins_dir = mux_config.get_plugins_dir()
    loaded: list[ModuleType] = []
    if os.path.isdir(plugins_dir):
        for path in sorted(glob.glob(os.path.join(plugins_dir, '*.py'))):
            base = os.path.basename(path)
            if base.startswith('_') or base.startswith('.'):
                continue
            mod = _load_plugin_file(path)
            if mod is not None:
                loaded.append(mod)

    with _LOCK:
        _PLUGINS = loaded
        _LOADED = True
        return list(_PLUGINS)


def reload_plugins(boss: Any = None) -> list[ModuleType]:
    """Reload all external plugins (invoking on_load on newly loaded modules when boss is provided)."""
    plugins = load_plugins(force=True)
    if boss is not None:
        dispatch_lifecycle('on_load', boss, {})
    return plugins


def get_plugins() -> list[ModuleType]:
    return load_plugins(force=False)


def mark_tab_bars_dirty(boss: Any = None) -> None:
    """Thread-safe helper for plugins to schedule a tab bar redraw.

    Safe to call from background worker threads (never calls Kitty's C `add_timer`
    off the main thread; increments a dirty counter polled by watcher `_periodic_tick`).
    """
    global _DIRTY_VERSION
    with _LOCK:
        _DIRTY_VERSION += 1

    if threading.current_thread() is not threading.main_thread():
        return

    b = boss
    if b is None:
        with suppress(Exception):
            from kitty.fast_data_types import get_boss
            b = get_boss()
    if b is None:
        return
    for tm in getattr(b, 'all_tab_managers', ()):
        with suppress(Exception):
            tm.mark_tab_bar_dirty()


def notify(boss: Any, title: str, body: str = '', window_id: int | None = None) -> None:
    """Helper for plugins to emit a desktop notification via Kitty."""
    if boss is None:
        return
    target = (
        boss.window_id_map.get(window_id) if window_id is not None else None
    ) or getattr(boss, 'active_window', None)
    if target is None:
        return
    with suppress(Exception):
        from kitty.notifications import OnlyWhen
        nc = boss.notification_manager.create_notification_cmd()
        nc.title = title
        nc.body = body
        nc.only_when = OnlyWhen.always
        nc.identifier = f'{INTERNAL_NOTIFICATION_ID_PREFIX}{uuid.uuid4().hex[:8]}'
        boss.notification_manager.notify_with_command(nc, target.id)


def dispatch_lifecycle(hook_name: str, *args: Any, **kwargs: Any) -> bool:
    """Call an optional lifecycle hook across all loaded plugins. Returns True if any returns truthy."""
    any_truthy = False
    for mod in get_plugins():
        fn = getattr(mod, hook_name, None)
        if callable(fn):
            try:
                if fn(*args, **kwargs):
                    any_truthy = True
            except Exception as err:
                _log_error(f'kitty_mux: plugin {mod.__name__}.{hook_name} failed: {err}')
    return any_truthy


def wake_host_panes(
    boss: Any,
    host: str,
    *,
    reset: bool = False,
    skip_hook: bool = True,
) -> int:
    """Wake `mux_bridge` and send SIGUSR2 to waiting `mux_attach.py` / `ssh.py` panes for `host`.

    Must access `boss` only on Kitty's main thread; if invoked from a background
    thread (e.g. by an external plugin), marshals execution onto the main thread.
    """
    if boss is None or not host:
        return 0
    if threading.current_thread() is not threading.main_thread():
        from . import mainthread
        mainthread.call_on_main(lambda: wake_host_panes(boss, host, reset=reset, skip_hook=skip_hook))
        return 0

    from . import mux_bridge
    from . import mux_proto
    from . import paths
    from . import registry
    from . import remote_context

    woken = 0
    bridge_payload: dict[str, Any] = {'host': host, 'reset': bool(reset)}
    if skip_hook:
        bridge_payload['skip_hook'] = True
    if mux_bridge.notify_bridge_control(mux_proto.MSG_RETRY_NOW, bridge_payload):
        woken += 1
    for w in list(getattr(boss, 'all_windows', ()) or ()):
        if getattr(w, 'destroyed', False):
            continue
        ctx = remote_context.detect_remote_context(w)
        ws = registry.get_workspace_for_window(w)
        w_host = (ws.get('host') if ws else None) or ctx.get('host') or ''
        if w_host != host:
            continue
        child = getattr(w, 'child', None)
        pid = getattr(child, 'pid', None) if child is not None else None
        cmdline = list(getattr(child, 'cmdline', ()) or ()) if child is not None else []
        if not pid:
            continue
        bases = {os.path.basename(str(tok)) for tok in cmdline}
        if 'mux_attach.py' in bases:
            with suppress(OSError):
                os.kill(int(pid), signal.SIGUSR2)
                woken += 1
            continue
        if 'ssh.py' not in bases:
            continue
        # Only signal processes actively parked in _wait_for_retry (safe for live & older ssh.py)
        wait_marker = paths.ssh_wait_marker_path(int(pid))
        if not os.path.exists(wait_marker):
            continue
        pause_marker = paths.ssh_pause_marker_path(int(pid))
        with suppress(OSError):
            if os.path.exists(pause_marker):
                os.unlink(pause_marker)
        with suppress(OSError):
            os.kill(int(pid), signal.SIGUSR2)
            woken += 1
    return woken


def pause_host_panes(
    boss: Any,
    host: str,
    *,
    detail: str = '',
    auth_failed: bool = False,
) -> int:
    """Pause pending reconnects for `host` on `mux_bridge` and waiting `ssh.py` panes.

    Used when a pre-reconnect plugin hook is cancelled, fails, or defers an automatic
    auth prompt so panes return immediately to a clean paused prompt instead of hanging.
    """
    if boss is None or not host:
        return 0
    if threading.current_thread() is not threading.main_thread():
        from . import mainthread
        mainthread.call_on_main(
            lambda: pause_host_panes(boss, host, detail=detail, auth_failed=auth_failed)
        )
        return 0

    from . import mux_bridge
    from . import mux_proto
    from . import paths
    from . import registry
    from . import remote_context

    paused = 0
    bridge_payload: dict[str, Any] = {
        'host': host,
        'pause': True,
        'detail': str(detail or ''),
        'auth_failed': bool(auth_failed),
    }
    if mux_bridge.notify_bridge_control(mux_proto.MSG_RETRY_NOW, bridge_payload):
        paused += 1
    for w in list(getattr(boss, 'all_windows', ()) or ()):
        if getattr(w, 'destroyed', False):
            continue
        ctx = remote_context.detect_remote_context(w)
        ws = registry.get_workspace_for_window(w)
        w_host = (ws.get('host') if ws else None) or ctx.get('host') or ''
        if w_host != host:
            continue
        child = getattr(w, 'child', None)
        pid = getattr(child, 'pid', None) if child is not None else None
        cmdline = list(getattr(child, 'cmdline', ()) or ()) if child is not None else []
        if not pid:
            continue
        bases = {os.path.basename(str(tok)) for tok in cmdline}
        if 'ssh.py' not in bases:
            continue
        wait_marker = paths.ssh_wait_marker_path(int(pid))
        if not os.path.exists(wait_marker):
            continue
        pause_marker = paths.ssh_pause_marker_path(int(pid))
        tmp_path = f'{pause_marker}.{os.getpid()}.tmp'
        with suppress(OSError):
            paths.ensure_state_dir()
            with open(tmp_path, 'w', encoding='utf-8') as pf:
                pf.write(('1\n' if auth_failed else '0\n') + str(detail or '').replace('\n', ' ').strip() + '\n')
            os.replace(tmp_path, pause_marker)
            paused += 1
    return paused


def prepare_host_before_reconnect(
    boss: Any,
    host: str,
    on_ready: Any,
    *,
    reset: bool = False,
    auth_failed: bool = False,
    auto: bool = False,
    window: Any = None,
    reason: str = '',
    only_if_handled: bool = False,
) -> bool:
    """Give external plugins a chance to prepare `host` before reconnecting SSH/mux panes.

    Plugins may define ``on_before_reconnect(boss, host, on_ready, ctx) -> bool``, where
    ``ctx`` contains ``reset`` (bool), ``auth_failed`` (bool), ``auto`` (bool),
    ``window`` (optional Kitty Window), and ``reason`` (concise disconnect error).
    Returning True means the plugin takes ownership of invoking ``on_ready(ok: bool, ...)``
    on Kitty's main thread once preparation (e.g. local credential/cert refresh) finishes.
    If no plugin handles it, calls ``on_ready(True)`` immediately (unless
    ``only_if_handled=True``) and returns False.
    """
    h = (host or '').strip()
    if boss is None or not h:
        if not only_if_handled:
            on_ready(True)
        return False
    from . import ssh_util
    if ssh_util.is_local_host(h) or not ssh_util.is_valid_host(h):
        if not only_if_handled:
            on_ready(True)
        return False
    ctx: dict[str, Any] = {
        'reset': bool(reset),
        'auth_failed': bool(auth_failed),
        'auto': bool(auto),
        'window': window,
        'reason': str(reason or ''),
    }
    for mod in get_plugins():
        fn = getattr(mod, 'on_before_reconnect', None)
        if callable(fn):
            try:
                if fn(boss, h, on_ready, ctx):
                    return True
            except Exception as err:
                _log_error(f'kitty_mux: plugin {mod.__name__}.on_before_reconnect failed: {err}')
    if not only_if_handled:
        on_ready(True)
    return False


def trigger_reconnect_host(
    boss: Any,
    host: str,
    window: Any = None,
    *,
    reset: bool = False,
    auth_failed: bool = False,
    auto: bool = False,
    reason: str = '',
    only_if_handled: bool = False,
) -> bool:
    """Coordinate a single host-wide reconnect across `mux_bridge` and `ssh.py` panes for `host`.

    Gives external plugins first chance via `on_before_reconnect(boss, host, on_ready, ctx)`
    (or legacy `on_reconnect_host(boss, host, window)` for explicit reconnects). When
    `only_if_handled=True` and no plugin claims `host`, returns False without modifying
    ControlMasters so callers can proceed directly with their normal reconnect path.
    Otherwise resets stale ControlMasters for `host` off the main thread and wakes all
    matching panes on the main thread via `mainthread.run_async`.
    """
    from . import mainthread
    from . import ssh_util
    from . import telemetry

    h = (host or '').strip()
    if boss is None or not h:
        return False
    if not ssh_util.is_local_host(h) and not ssh_util.is_valid_host(h):
        return False

    def _on_ready(ok: bool, detail: str = '', *, wake_reset: bool | None = None) -> None:
        if ok:
            eff_reset = bool(reset) if wake_reset is None else bool(wake_reset)
            if eff_reset:
                wake_host_panes(boss, h, reset=True, skip_hook=True)
            else:
                wake_host_panes(boss, h)
        else:
            pause_host_panes(
                boss,
                h,
                detail=detail or reason or 'Pre-reconnect hook cancelled',
                auth_failed=True,
            )

    if prepare_host_before_reconnect(
        boss,
        h,
        _on_ready,
        reset=reset,
        auth_failed=auth_failed,
        auto=auto,
        window=window,
        reason=reason,
        only_if_handled=True,
    ):
        return True

    if not auto and dispatch_lifecycle('on_reconnect_host', boss, h, window):
        return True

    if only_if_handled:
        return False

    def _worker() -> list[str]:
        return telemetry.reset_ssh_control_masters({h}, include_all_config_hosts=False)

    def _on_done(_res: Any, err: BaseException | None) -> None:
        if err is not None:
            _log_error(f'kitty_mux: reconnect reset for {h} failed: {err}')
        if reset:
            wake_host_panes(boss, h, reset=True, skip_hook=True)
        else:
            wake_host_panes(boss, h)

    mainthread.run_async(_worker, _on_done, name=f'kitty-mux-reconnect-{h}')
    return True


def prepare_host_before_resurrect(
    boss: Any,
    host: str,
    on_ready: Any,
    *,
    only_if_handled: bool = False,
) -> bool:
    """Give external plugins a chance to prepare `host` before resurrecting or attaching workspaces.

    Plugins may define ``on_before_resurrect(boss, host, on_ready) -> bool``.
    Returning True means the plugin takes ownership of invoking ``on_ready(ok: bool)``
    on Kitty's main thread once preparation (e.g. credential refresh or remote mount
    readiness) finishes. If no plugin handles it, calls ``on_ready(True)`` immediately
    (unless ``only_if_handled=True``) and returns False.
    """
    h = (host or '').strip()
    if boss is None or not h:
        if not only_if_handled:
            on_ready(True)
        return False
    from . import ssh_util
    if ssh_util.is_local_host(h):
        h = ssh_util.LOCAL_HOST_ALIAS
    elif not ssh_util.is_valid_host(h):
        if not only_if_handled:
            on_ready(True)
        return False
    for mod in get_plugins():
        fn = getattr(mod, 'on_before_resurrect', None)
        if callable(fn):
            try:
                if fn(boss, h, on_ready):
                    return True
            except Exception as err:
                _log_error(f'kitty_mux: plugin {mod.__name__}.on_before_resurrect failed: {err}')
    if not only_if_handled:
        on_ready(True)
    return False


def collect_pills(hook_name: str, ctx: dict[str, Any]) -> list[tuple[int, list[tuple[str, int, bool]], int]]:
    """Collect normalized `(order, segments, bg_rgb)` pills from all plugins.

    Plugins may return dicts:
      {'segments': [(text, fg_rgb, bold), ...], 'bg': bg_rgb, 'order': 30}
    or tuples:
      (segments, bg_rgb) or (order, segments, bg_rgb)
    """
    out: list[tuple[int, list[tuple[str, int, bool]], int]] = []
    default_order = 30
    for idx, mod in enumerate(get_plugins()):
        fn = getattr(mod, hook_name, None)
        if not callable(fn):
            continue
        try:
            items = fn(ctx) or ()
        except Exception as err:
            _log_error(f'kitty_mux: plugin {mod.__name__}.{hook_name} failed: {err}')
            continue
        for item in items:
            order = default_order + idx
            segs: Any = None
            bg: Any = None
            if isinstance(item, dict):
                segs = item.get('segments')
                bg = item.get('bg')
                if 'order' in item and item['order'] is not None:
                    with suppress(ValueError, TypeError):
                        order = int(item['order'])
            elif isinstance(item, (tuple, list)):
                if len(item) == 2:
                    segs, bg = item
                elif len(item) == 3:
                    order, segs, bg = item
            if isinstance(segs, list) and segs and isinstance(bg, int):
                out.append((order, segs, bg))
    return out


def dispatch_action(action: str, args: list[str], target_window_id: int, boss: Any) -> bool:
    """Route unknown kitten actions to external plugins implementing `handle_action`."""
    for mod in get_plugins():
        fn = getattr(mod, 'handle_action', None)
        if not callable(fn):
            continue
        try:
            if fn(action, args, target_window_id, boss):
                return True
        except Exception as err:
            _log_error(f'kitty_mux: plugin {mod.__name__}.handle_action({action!r}) failed: {err}')
    return False


def collect_hotkey_descriptions() -> dict[str, tuple[str, str, int]]:
    """Collect extra hotkey descriptions from config and external plugins."""
    merged: dict[str, tuple[str, str, int]] = {}
    cfg = mux_config.load_config()
    cfg_descs = ((cfg.get('hotkeys') or {}).get('descriptions') or {})
    if isinstance(cfg_descs, dict):
        for act, val in cfg_descs.items():
            if isinstance(val, (list, tuple)) and len(val) >= 2:
                cat = str(val[0])
                desc = str(val[1])
                order = int(val[2]) if len(val) >= 3 else 50
                merged[str(act)] = (cat, desc, order)

    for mod in get_plugins():
        descs = getattr(mod, 'HOTKEY_DESCRIPTIONS', None)
        if isinstance(descs, dict):
            for act, val in descs.items():
                if isinstance(val, (list, tuple)) and len(val) >= 2:
                    cat = str(val[0])
                    desc = str(val[1])
                    order = int(val[2]) if len(val) >= 3 else 50
                    merged[str(act)] = (cat, desc, order)
    return merged
