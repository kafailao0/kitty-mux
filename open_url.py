"""Kitty URL router for OSC 1337 SetUserVar=open_url and mouse/hints clicks.

Routes HTTP(S) URLs to per-host / per-URL-pattern opener commands configured in
`~/.config/kitty/kitty_mux.toml` under `[open_url]`.
"""

from __future__ import annotations

from collections import deque
from contextlib import suppress
import re
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from . import config as mux_config
from . import state as shpool_state

USER_VAR_NAME = 'open_url'
_NO_WHITESPACE_OR_CTRL = re.compile(r'^[^\s\x00-\x1f\x7f]+$')
_HOOK_REV = 1

# P1-8: Origin guard + sliding-window rate limits for OSC 1337 SetUserVar=open_url
# (prevents untrusted/background panes or bursts from tab-flooding the browser).
PER_WINDOW_COOLDOWN_SECS = 2.0
GLOBAL_WINDOW_SECS = 10.0
GLOBAL_MAX_OPENS = 3

_RATE_LOCK = threading.Lock()
_LAST_OPEN_BY_WIN: dict[int, float] = {}
_GLOBAL_OPENS: deque[float] = deque()


def _is_valid_http_url(url: str) -> bool:
    """Return True if url is a well-formed HTTP(S) URL with a non-empty host."""
    if not url or not _NO_WHITESPACE_OR_CTRL.match(url):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme.lower() in ('http', 'https') and bool(parsed.netloc)


def _window_host(window: Any) -> str:
    if window is None:
        return 'local'
    with suppress(Exception):
        ws = shpool_state.get_workspace_for_window(window)
        if ws and ws.get('host'):
            return str(ws['host']).strip() or 'local'
    with suppress(Exception):
        ctx = shpool_state.detect_remote_context(window)
        if ctx.get('host'):
            return str(ctx['host']).strip() or 'local'
    return 'local'


def _program_for_url(url: str, window: Any) -> list[str] | None:
    if not mux_config.feature_enabled('open_url', True):
        return None
    host = _window_host(window)
    return mux_config.resolve_open_url_program(url, host=host)


def install_open_url_hook(boss: Any) -> None:
    """Wrap `boss.open_url` so mouse clicks, hints, and user-var opens respect `[open_url]`."""
    if boss is None:
        return
    orig = getattr(boss, '_kitty_mux_orig_open_url', None)
    if orig is None:
        orig = boss.open_url
        boss._kitty_mux_orig_open_url = orig
    if getattr(boss, '_kitty_mux_open_url_hook_rev', 0) == _HOOK_REV:
        return

    def _wrapped(
        url: str | list[str],
        program: str | list[str] | None = None,
        cwd: str | None = None,
    ) -> None:
        eff_program = program
        if eff_program is None:
            first_url = url if isinstance(url, str) else (url[0] if url else '')
            if isinstance(first_url, str) and _is_valid_http_url(first_url.strip()):
                win = getattr(boss, 'active_window', None)
                resolved = _program_for_url(first_url.strip(), win)
                if resolved:
                    eff_program = resolved
        return orig(url, program=eff_program, cwd=cwd)

    boss.open_url = _wrapped
    boss._kitty_mux_open_url_hook_rev = _HOOK_REV


def _is_origin_allowed(boss: Any, window: Any) -> bool:
    """Origin guard (P1-8): only allow OSC 1337 open_url from a live focused/active pane
    unless `[open_url] allow_background = true` is explicitly configured."""
    if window is None or getattr(window, 'destroyed', False):
        return False
    ou_cfg = mux_config.load_config().get('open_url') or {}
    if isinstance(ou_cfg, dict) and bool(ou_cfg.get('allow_background', False)):
        return True
    if getattr(window, 'is_focused', False):
        return True
    active_win = getattr(boss, 'active_window', None) if boss is not None else None
    return active_win is not None and active_win is window


def _consume_rate_limit(window_id: int | None, *, now: float | None = None) -> bool:
    """Return True and record timestamp if within per-window & global rate limits (P1-8 / F-6)."""
    t = time.monotonic() if now is None else float(now)
    wid = int(window_id) if window_id is not None else -1
    with _RATE_LOCK:
        cutoff = t - GLOBAL_WINDOW_SECS
        while _GLOBAL_OPENS and _GLOBAL_OPENS[0] < cutoff:
            _GLOBAL_OPENS.popleft()
        # F-6: Prune expired per-window entries so _LAST_OPEN_BY_WIN never grows unboundedly.
        win_cutoff = t - PER_WINDOW_COOLDOWN_SECS
        expired = [k for k, ts in _LAST_OPEN_BY_WIN.items() if ts < win_cutoff]
        for k in expired:
            del _LAST_OPEN_BY_WIN[k]
        if len(_GLOBAL_OPENS) >= GLOBAL_MAX_OPENS:
            return False
        last_w = _LAST_OPEN_BY_WIN.get(wid)
        if last_w is not None and (t - last_w) < PER_WINDOW_COOLDOWN_SECS:
            return False
        _LAST_OPEN_BY_WIN[wid] = t
        _GLOBAL_OPENS.append(t)
        return True


def reset_for_tests() -> None:
    with _RATE_LOCK:
        _LAST_OPEN_BY_WIN.clear()
        _GLOBAL_OPENS.clear()


def open_url_for_window(boss: Any, window: Any, url: str) -> bool:
    """Open `url` using the `[open_url]` program resolved for `window`'s host."""
    clean = (url or '').strip()
    if not _is_valid_http_url(clean):
        return False
    program = _program_for_url(clean, window)
    orig = getattr(boss, '_kitty_mux_orig_open_url', None) or boss.open_url
    orig(clean, program=program)
    return True


def _clear_open_url_var(window: Any) -> None:
    if window is None:
        return
    uv = getattr(window, 'user_vars', None)
    if isinstance(uv, dict):
        uv.pop(USER_VAR_NAME, None)


def on_set_user_var(boss: Any, window: Any, data: dict[str, Any], *, now: float | None = None) -> bool:
    """Open valid HTTP(S) URLs emitted via OSC 1337 SetUserVar=open_url (with origin + rate guards)."""
    if data.get('key') != USER_VAR_NAME:
        return False
    raw = data.get('value')
    # F-6: Always clear the one-shot open_url user var after handling so it isn't retained in state/snapshots.
    _clear_open_url_var(window)
    if not isinstance(raw, str):
        return False
    clean = raw.strip()
    if not _is_valid_http_url(clean):
        return False
    if not _is_origin_allowed(boss, window):
        return False
    if not _consume_rate_limit(getattr(window, 'id', None), now=now):
        return False
    return open_url_for_window(boss, window, clean)
