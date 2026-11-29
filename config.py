"""Configuration loader for kitty-mux (~/.config/kitty/kitty_mux.toml).

Uses stdlib `tomllib` on Python 3.11+ with a zero-dependency subset fallback
for Python 3.9/3.10 (e.g., macOS system `/usr/bin/python3`).
"""

from __future__ import annotations

import ast
from contextlib import suppress
import os
import re
import threading
from typing import Any

try:
    import tomllib  # type: ignore[import-not-found]
except ImportError:
    tomllib = None  # type: ignore[assignment]

_LOCK = threading.Lock()
_CACHE: dict[str, Any] | None = None
_CACHE_MTIME: float = -1.0
_CACHE_PATH: str = ''

DEFAULT_CONFIG: dict[str, Any] = {
    'features': {
        'workspaces': True,
        'telemetry': True,
        'session_prefill': True,
        'open_url': True,
    },
    'statusbar': {
        'host_aliases': {},
        'host_colors': {},
        'home_dirs': [],
        'path_workspace_patterns': [],
        'auto_hide_patterns': [],
        'agent_commands': ['agy', 'antigravity-cli', 'claude', 'codex'],
    },
    'session_prefill': {
        'resume_commands': {
            'agy': 'agy -c',
        },
    },
    'hotkeys': {
        'descriptions': {},
    },
}


def get_config_dir() -> str:
    try:
        from kitty.constants import config_dir
        if config_dir:
            return config_dir
    except Exception:
        pass
    xdg = os.environ.get('XDG_CONFIG_HOME')
    if xdg:
        return os.path.join(os.path.expanduser(xdg), 'kitty')
    return os.path.expanduser('~/.config/kitty')


def get_config_path() -> str:
    env_path = os.environ.get('KITTY_MUX_CONFIG', '').strip()
    if env_path:
        return os.path.expanduser(env_path)
    return os.path.join(get_config_dir(), 'kitty_mux.toml')


def get_plugins_dir() -> str:
    env_dir = os.environ.get('KITTY_MUX_PLUGINS_DIR', '').strip()
    if env_dir:
        return os.path.expanduser(env_dir)
    return os.path.join(get_config_dir(), 'kitty_mux.d')


def _strip_toml_comment(line: str) -> str:
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_quote == '"' and ch == '\\':
            escaped = True
            continue
        if in_quote is not None:
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch == '#':
            return line[:idx]
    return line


def _parse_toml_value(raw: str) -> Any:
    s = raw.strip()
    if not s:
        return ''
    if s == 'true':
        return True
    if s == 'false':
        return False
    if s.startswith('[') and s.endswith(']'):
        inner = s[1:-1].strip()
        if not inner:
            return []
        with suppress(Exception):
            val = ast.literal_eval(s.replace('true', 'True').replace('false', 'False'))
            if isinstance(val, list):
                return val
        return []
    if s.startswith('{') and s.endswith('}'):
        with suppress(Exception):
            # Convert simple inline table `{ a = 1, b = "x" }` if needed
            out: dict[str, Any] = {}
            inner = s[1:-1].strip()
            if not inner:
                return out
            for part in inner.split(','):
                if '=' in part:
                    k, v = part.split('=', 1)
                    out[k.strip().strip('"\'')] = _parse_toml_value(v)
            return out
        return {}
    with suppress(Exception):
        return ast.literal_eval(s)
    return s.strip('"\'')


def _parse_toml_fallback(text: str) -> dict[str, Any]:
    """Minimal TOML subset parser for Python < 3.11 (tables, strings, bools, ints, lists)."""
    root: dict[str, Any] = {}
    cur = root
    for raw_line in text.splitlines():
        line = _strip_toml_comment(raw_line).strip()
        if not line:
            continue
        if line.startswith('[') and line.endswith(']') and not line.startswith('[['):
            sec = line[1:-1].strip()
            parts = [p.strip().strip('"\'') for p in re.split(r'\.(?=(?:[^"]*"[^"]*")*[^"]*$)', sec) if p.strip()]
            cur = root
            for part in parts:
                nxt = cur.get(part)
                if not isinstance(nxt, dict):
                    nxt = {}
                    cur[part] = nxt
                cur = nxt
            continue
        if '=' in line:
            key, val = line.split('=', 1)
            k = key.strip().strip('"\'')
            cur[k] = _parse_toml_value(val)
    return root


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for k, v in base.items():
        merged[k] = _deep_merge(v, {}) if isinstance(v, dict) else (list(v) if isinstance(v, list) else v)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        elif isinstance(v, list):
            merged[k] = list(v)
        else:
            merged[k] = v
    return merged


def load_config(force: bool = False) -> dict[str, Any]:
    """Load and cache `~/.config/kitty/kitty_mux.toml`, auto-reloading when mtime changes."""
    global _CACHE, _CACHE_MTIME, _CACHE_PATH
    path = get_config_path()
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = -1.0

    with _LOCK:
        if not force and _CACHE is not None and _CACHE_PATH == path and _CACHE_MTIME == mtime:
            return _CACHE

    parsed: dict[str, Any] = {}
    if mtime >= 0.0:
        with suppress(Exception):
            with open(path, 'rb') as f:
                raw_bytes = f.read()
            if tomllib is not None:
                data = tomllib.loads(raw_bytes.decode('utf-8'))
            else:
                data = _parse_toml_fallback(raw_bytes.decode('utf-8'))
            if isinstance(data, dict):
                parsed = data

    merged = _deep_merge(DEFAULT_CONFIG, parsed)
    with _LOCK:
        _CACHE = merged
        _CACHE_MTIME = mtime
        _CACHE_PATH = path
    return merged


def reload_config() -> dict[str, Any]:
    return load_config(force=True)


def feature_enabled(name: str, default: bool = True) -> bool:
    cfg = load_config()
    feats = cfg.get('features') or {}
    val = feats.get(name, default)
    return bool(val)
