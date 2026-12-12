"""Example external kitty-mux plugin (~/.config/kitty/kitty_mux.d/10_auth_chip.py).

Drop any `.py` file into `~/.config/kitty/kitty_mux.d/` (outside the kitty-mux
git repo) to add machine-specific tab-bar chips, async pollers, lifecycle hooks,
or custom kitten actions without modifying kitty-mux itself.
"""

from __future__ import annotations

import subprocess
import threading
import time
from typing import Any

from kitty_mux import plugins as mux_plugins

# Optional: register human-readable descriptions for custom bindings in hotkeys_panel.py
HOTKEY_DESCRIPTIONS: dict[str, tuple[str, str, int]] = {
    'kitten kitty_mux/kitten.py refresh_auth': ('tools', 'Refresh auth status chip', 45),
}

_LOCK = threading.Lock()
_CACHE: dict[str, tuple[str, str, float]] = {}  # host_key -> (text, severity, updated_at)
_LAST_ATTEMPT: dict[str, float] = {}  # host_key -> monotonic ts of last poll attempt (incl. failures)
_INFLIGHT: set[str] = set()
_POLL_TTL = 30.0
_ICON_KEY = '\U000f0306'  # 󰌆


def _poll_auth_async(host_key: str, ssh_bin: str, is_local: bool, cm_alive: Any = None) -> None:
    with _LOCK:
        if host_key in _INFLIGHT:
            return
        _INFLIGHT.add(host_key)
        _LAST_ATTEMPT[host_key] = time.monotonic()

    def _worker() -> None:
        text = ''
        severity = 'green'
        try:
            # P1-8: Run ControlMaster liveness check on the worker thread (never inside draw_tab!).
            if not is_local and callable(cm_alive) and not cm_alive(host_key):
                return
            # Replace this with your own local or SSH status command (e.g. SSO / VPN / cert check)
            if is_local:
                res = subprocess.run(
                    ['sh', '-c', 'echo "8h"'],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    check=False,
                )
            else:
                res = subprocess.run(
                    [ssh_bin, '-n', '-T', '-o', 'ControlMaster=no', '-o', 'BatchMode=yes', '--', host_key, 'echo "8h"'],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    check=False,
                )
            if res.returncode == 0 and res.stdout.strip():
                text = res.stdout.strip().splitlines()[0]
                severity = 'green'
            else:
                text = 'expired'
                severity = 'red'
        except Exception:
            text = ''
        finally:
            now = time.monotonic()
            with _LOCK:
                _INFLIGHT.discard(host_key)
                _LAST_ATTEMPT[host_key] = now
                if text:
                    _CACHE[host_key] = (text, severity, now)
            if text:
                mux_plugins.mark_tab_bars_dirty()

    threading.Thread(target=_worker, name=f'kitty-mux-auth-{host_key}', daemon=True).start()


def get_right_pills(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    """Return custom right-tray pills for the active OS window.

    Built-in right-tray order:
      - 10: Notification / AI agent summary pill
      - 20: Local / remote CPU/RAM/Disk sysstat pill
    Higher `order` values appear further right (and survive narrow windows longest).
    """
    is_local = bool(ctx.get('is_local'))
    host_key = '__local__' if is_local else str(ctx.get('remote_host') or '__local__')
    helpers = ctx.get('helpers') or {}
    ssh_bin = str(helpers.get('ssh_bin') or 'ssh')
    cm_alive = helpers.get('is_control_master_alive')

    now = time.monotonic()
    with _LOCK:
        cached = _CACHE.get(host_key)
        last_attempt = _LAST_ATTEMPT.get(host_key)

    stale_cache = cached is None or (now - cached[2]) > _POLL_TTL
    retry_ready = last_attempt is None or (now - last_attempt) > _POLL_TTL
    if stale_cache and retry_ready:
        _poll_auth_async(host_key, ssh_bin, is_local, cm_alive=cm_alive)

    if not cached:
        return []

    text, severity, _ = cached
    palette = ctx['palette']
    bg = palette['green'] if severity == 'green' else (palette['yellow'] if severity == 'yellow' else palette['red'])
    return [
        {
            'order': 40,
            'segments': [(f'{_ICON_KEY} {text}', palette['crust'], False)],
            'bg': bg,
        }
    ]


def handle_action(action: str, args: list[str], target_window_id: int, boss: Any) -> bool:
    """Handle custom `kitten kitty_mux/kitten.py <action>` invocations."""
    if action != 'refresh_auth':
        return False
    with _LOCK:
        _CACHE.clear()
        _LAST_ATTEMPT.clear()
    mux_plugins.mark_tab_bars_dirty(boss)
    mux_plugins.notify(boss, 'Auth status', 'Refreshing auth chip…', window_id=target_window_id)
    return True


def on_before_reconnect(boss: Any, host: str, on_ready: Any, ctx: dict[str, Any]) -> bool:
    """Optional pre-reconnect hook called before `mux_bridge.py` / `mux_attach.py` / `ssh.py` reconnects.

    Return True to take ownership of invoking `on_ready(ok: bool, detail: str = '')` on
    Kitty's main thread after refreshing local credentials or SSO tokens for `host`.
    Return False to let kitty-mux reconnect immediately without intervention.
    """
    _ = (boss, host, on_ready, ctx)
    return False
