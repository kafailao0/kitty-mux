"""Atomic JSON persistence helpers for kitty-mux.

All state files written by Kitty or external TUI processes should go through
`atomic_write_json` so concurrent readers never observe truncated/torn files.
"""

from __future__ import annotations

from contextlib import suppress
import json
import os
import tempfile
from typing import Any


def atomic_write_json(
    path: str,
    data: Any,
    *,
    indent: int | None = None,
    sort_keys: bool = False,
    separators: tuple[str, str] | None = None,
    mode: int = 0o600,
    dir_mode: int = 0o700,
) -> bool:
    """Atomically write `data` as UTF-8 JSON to `path` via temp file + `os.replace`."""
    parent = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(parent, mode=dir_mode, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix='.kmux-json-', dir=parent)
    except OSError:
        return False

    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=indent, sort_keys=sort_keys, separators=separators)
            f.flush()
        with suppress(OSError):
            os.chmod(tmp, mode)
        os.replace(tmp, path)
        return True
    except Exception:
        with suppress(OSError):
            os.unlink(tmp)
        return False


def read_json(path: str, default: Any = None) -> Any:
    """Read UTF-8 JSON from `path`, returning `default` on missing or corrupt files."""
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default
