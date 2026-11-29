"""Kitty watcher module to open HTTP(S) URLs sent via OSC 1337 SetUserVar=open_url."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

USER_VAR_NAME = 'open_url'
_NO_WHITESPACE_OR_CTRL = re.compile(r'^[^\s\x00-\x1f\x7f]+$')


def _is_valid_http_url(url: str) -> bool:
    """Return True if url is a well-formed HTTP(S) URL with a non-empty host."""
    if not url or not _NO_WHITESPACE_OR_CTRL.match(url):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme.lower() in ('http', 'https') and bool(parsed.netloc)


def on_set_user_var(boss: Any, window: Any, data: dict[str, Any]) -> None:
    """Open valid HTTP(S) URLs emitted via OSC 1337 SetUserVar=open_url."""
    if data.get('key') != USER_VAR_NAME:
        return
    raw = data.get('value')
    if not isinstance(raw, str):
        return
    url = raw.strip()
    if _is_valid_http_url(url):
        boss.open_url(url)
