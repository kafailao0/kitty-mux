"""Kitty URL router for OSC 1337 SetUserVar=open_url and mouse/hints clicks.

Routes HTTP(S) URLs to per-host / per-URL-pattern opener commands configured in
`~/.config/kitty/kitty_mux.toml` under `[open_url]`.
"""

from __future__ import annotations

from contextlib import suppress
import re
from typing import Any
from urllib.parse import urlsplit

from . import config as mux_config
from . import state as shpool_state

USER_VAR_NAME = 'open_url'
_NO_WHITESPACE_OR_CTRL = re.compile(r'^[^\s\x00-\x1f\x7f]+$')
_HOOK_REV = 1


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


def open_url_for_window(boss: Any, window: Any, url: str) -> None:
    """Open `url` using the `[open_url]` program resolved for `window`'s host."""
    clean = (url or '').strip()
    if not _is_valid_http_url(clean):
        return
    program = _program_for_url(clean, window)
    orig = getattr(boss, '_kitty_mux_orig_open_url', None) or boss.open_url
    orig(clean, program=program)


def on_set_user_var(boss: Any, window: Any, data: dict[str, Any]) -> None:
    """Open valid HTTP(S) URLs emitted via OSC 1337 SetUserVar=open_url."""
    if data.get('key') != USER_VAR_NAME:
        return
    raw = data.get('value')
    if not isinstance(raw, str):
        return
    open_url_for_window(boss, window, raw)
