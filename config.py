"""Configuration loader for kitty-mux (~/.config/kitty/kitty_mux.toml).

Uses stdlib `tomllib` on Python 3.11+ with a zero-dependency subset fallback
for Python 3.9/3.10 (e.g., macOS system `/usr/bin/python3`).
"""

from __future__ import annotations

import ast
from contextlib import suppress
import fnmatch
import hashlib
import math
import os
import re
import shlex
import tempfile
import threading
from typing import Any

try:
    import tomllib  # type: ignore[import-not-found]
except ImportError:
    tomllib = None  # type: ignore[assignment]

_LOCK = threading.Lock()
_CACHE: dict[str, Any] | None = None
_CACHE_MTIME: float = -1.0
_CACHE_LOCAL_MTIME: float = -1.0
_CACHE_PATH: str = ''

MAX_REMOTE_HOST_CONFIG_BYTES = 32768
_REMOTE_HOST_CFG_LOCK = threading.Lock()
_REMOTE_HOST_CFG_CACHE: dict[str, tuple[str, dict[str, Any]]] = {}
_REMOTE_HOST_CFG_DISK_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}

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
        'use_osc_title': True,
        'ignore_title_patterns': [
            r'Antigravity CLI(:|\s*[·-]|$)',
            r'^\[[^\]]+\]\s',
        ],
        'agent_commands': ['agy', 'antigravity-cli', 'claude', 'codex'],
        'ssh_latency': 'degraded',
    },
    'session_prefill': {
        'resume_commands': {
            'agy': 'agy -c',
        },
    },
    'resurrect': {
        'enabled': True,
        'prefill_unlisted': True,
        'preserve_env': [],
        'commands': [
            'nvim',
            'vim',
            'vi',
            'htop',
            'btop',
            'lazygit',
            'yazi',
            'ranger',
            'agy',
            'antigravity-cli',
            'claude',
            'codex',
            'opencode',
            'gemini',
            'aider',
        ],
        'overrides': {
            'agy': 'agy -c',
            'antigravity-cli': 'antigravity-cli -c',
            'claude': 'claude --continue',
            'codex': 'codex resume --last',
        },
    },
    'hotkeys': {
        'descriptions': {},
        'sources': [],
    },
    'link_picker': {
        'fallback': 'builtin',
        'mode': 'background',
        'hosts': {},
        'modes': {},
    },
    'open_url': {
        'default': '',
        'hosts': {},
        'url_patterns': {},
    },
    'ssh': {
        'ssh_bin': '',
    },
    'transport': {
        'default': 'ssh',
        'hosts': {},
        'mux': {},
    },
    'ctl': {
        'allow_hosts': {},
        'allow_ops': [],
    },
    'tunnels': {
        'enabled': False,
        'allow_hosts': [],
        'allow_local_forward': True,
        'allow_remote_forward': False,
        'allowed_local_ports': [],
        'blocked_local_ports': [],
        'min_port': 1024,
        'default_ttl': '1h',
        'max_ttl': '4h',
        'max_per_host': 8,
        'max_total': 16,
        'notify': True,
    },
    'goto': {},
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


def get_local_config_path() -> str:
    """Return optional untracked local overlay path (`kitty_mux.local.toml` next to `kitty_mux.toml`)."""
    env_path = os.environ.get('KITTY_MUX_LOCAL_CONFIG', '').strip()
    if env_path:
        return os.path.expanduser(env_path)
    base = get_config_path()
    if base.lower().endswith('.toml'):
        return f'{base[:-5]}.local.toml'
    return f'{base}.local.toml'


def get_remote_host_cache_dir() -> str:
    """Return local cache directory for remote `~/.config/kitty-mux/host.toml` snapshots."""
    env_dir = os.environ.get('KITTY_MUX_REMOTE_CONFIG_CACHE_DIR', '').strip()
    if env_dir:
        return os.path.expanduser(env_dir)
    xdg = os.environ.get('XDG_CACHE_HOME', '').strip()
    base = os.path.expanduser(xdg) if xdg else os.path.expanduser('~/.cache')
    return os.path.join(base, 'kitty-mux', 'remote_hosts')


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


def _split_toml_top_level(s: str, sep: str) -> list[str]:
    """Split ``s`` by single-char ``sep`` outside quotes, brackets, and braces."""
    parts: list[str] = []
    cur: list[str] = []
    in_quote: str | None = None
    escaped = False
    depth = 0
    for ch in s:
        if escaped:
            cur.append(ch)
            escaped = False
            continue
        if in_quote == '"' and ch == '\\':
            cur.append(ch)
            escaped = True
            continue
        if in_quote is not None:
            cur.append(ch)
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
            cur.append(ch)
        elif ch in ('[', '{'):
            depth += 1
            cur.append(ch)
        elif ch in (']', '}'):
            depth = max(0, depth - 1)
            cur.append(ch)
        elif ch == sep and depth == 0:
            parts.append(''.join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append(''.join(cur))
    return parts


def _toml_bracket_delta(s: str) -> int:
    """Return net ``[``/``{`` minus ``]``/``}`` nesting depth outside quoted strings."""
    in_quote: str | None = None
    escaped = False
    delta = 0
    for ch in s:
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
        elif ch in ('[', '{'):
            delta += 1
        elif ch in (']', '}'):
            delta -= 1
    return delta


def _unquote_toml_string(s: str) -> str:
    if len(s) >= 6 and s.startswith("'''") and s.endswith("'''"):
        inner = s[3:-3]
        if inner.startswith('\r\n'):
            inner = inner[2:]
        elif inner.startswith('\n'):
            inner = inner[1:]
        return inner
    if len(s) >= 6 and s.startswith('"""') and s.endswith('"""'):
        inner = s[3:-3]
        if inner.startswith('\r\n'):
            inner = inner[2:]
        elif inner.startswith('\n'):
            inner = inner[1:]
        # Handle TOML line-ending backslash trimming (only odd-count trailing backslashes) and standard escapes
        inner = re.sub(r'(?<!\\)((?:\\\\)*)\\[ \t]*\r?\n[ \t\r\n]*', r'\1', inner)
        import json as _json
        with suppress(Exception):
            # Decode TOML basic-string escapes cleanly via unicode_escape-equivalent JSON decode
            parts_out: list[str] = []
            idx = 0
            ln = len(inner)
            while idx < ln:
                c = inner[idx]
                if c == '\\' and idx + 1 < ln:
                    nxt = inner[idx + 1]
                    if nxt in ('"', '\\', 'b', 'f', 'n', 'r', 't'):
                        parts_out.append(_json.loads('"\\' + nxt + '"'))
                        idx += 2
                        continue
                    if nxt == 'u' and idx + 6 <= ln:
                        parts_out.append(_json.loads('"\\' + inner[idx + 1 : idx + 6] + '"'))
                        idx += 6
                        continue
                    if nxt == 'U' and idx + 10 <= ln:
                        parts_out.append(chr(int(inner[idx + 2 : idx + 10], 16)))
                        idx += 10
                        continue
                parts_out.append(c)
                idx += 1
            return ''.join(parts_out)
        return inner
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        # TOML literal strings have NO backslash escaping
        return s[1:-1]
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        import json as _json
        with suppress(Exception):
            val = _json.loads(s)
            if isinstance(val, str):
                return val
        with suppress(Exception):
            val = ast.literal_eval(s)
            if isinstance(val, str):
                return val
        return s[1:-1]
    return s


def _set_dotted_key(target: dict[str, Any], key_parts: list[str], value: Any) -> None:
    if not key_parts:
        return
    cur = target
    for kp in key_parts[:-1]:
        nxt = cur.get(kp)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[kp] = nxt
        cur = nxt
    cur[key_parts[-1]] = value


def _parse_toml_value(raw: str) -> Any:
    """Quote-aware TOML value parser matching stdlib ``tomllib`` for strings, bools, numbers, arrays, inline tables."""
    s = raw.strip()
    if not s:
        return ''
    if s == 'true':
        return True
    if s == 'false':
        return False
    if (
        (len(s) >= 6 and s.startswith('"""') and s.endswith('"""'))
        or (len(s) >= 6 and s.startswith("'''") and s.endswith("'''"))
        or (len(s) >= 2 and s.startswith('"') and s.endswith('"'))
        or (len(s) >= 2 and s.startswith("'") and s.endswith("'"))
    ):
        return _unquote_toml_string(s)
    if s.startswith('[') and s.endswith(']'):
        inner = s[1:-1].strip()
        if not inner:
            return []
        items: list[Any] = []
        for elem in _split_toml_top_level(inner, ','):
            e = elem.strip()
            if not e:
                continue
            items.append(_parse_toml_value(e))
        return items
    if s.startswith('{') and s.endswith('}'):
        out: dict[str, Any] = {}
        inner = s[1:-1].strip()
        if not inner:
            return out
        for part in _split_toml_top_level(inner, ','):
            p = part.strip()
            if not p:
                continue
            kv = _split_toml_kv(p)
            if kv is not None:
                k_raw, v_raw = kv
                # F-6: Support dotted keys inside inline tables ({ a.b = 1 } -> {'a': {'b': 1}}).
                _set_dotted_key(out, _split_toml_key_path(k_raw.strip()), _parse_toml_value(v_raw))
        return out
    # Integers / floats (TOML allows underscore digit separators)
    num_clean = s.replace('_', '')
    with suppress(ValueError):
        return int(num_clean, 0)
    with suppress(ValueError):
        return float(num_clean)
    return _unquote_toml_string(s)


def _split_toml_kv(line: str) -> tuple[str, str] | None:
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
        elif ch == '=':
            return (line[:idx], line[idx + 1 :])
    return None


def _split_toml_key_path(sec: str) -> list[str]:
    return [_unquote_toml_string(p.strip()) for p in _split_toml_top_level(sec, '.') if p.strip()]


def _parse_toml_fallback(text: str) -> dict[str, Any]:
    """TOML subset parser for Python < 3.11 (tables, [[array_tables]], multi-line arrays, quote-safe values)."""
    root: dict[str, Any] = {}
    cur: dict[str, Any] = root
    lines = text.splitlines()
    i = 0
    n = len(lines)
    while i < n:
        line = _strip_toml_comment(lines[i]).strip()
        i += 1
        if not line:
            continue
        if line.startswith('[[') and line.endswith(']]'):
            parts = _split_toml_key_path(line[2:-2].strip())
            if not parts:
                continue
            parent = root
            for part in parts[:-1]:
                nxt = parent.get(part)
                if isinstance(nxt, list) and nxt and isinstance(nxt[-1], dict):
                    parent = nxt[-1]
                elif isinstance(nxt, dict):
                    parent = nxt
                else:
                    nxt = {}
                    parent[part] = nxt
                    parent = nxt
            arr = parent.get(parts[-1])
            if not isinstance(arr, list):
                arr = []
                parent[parts[-1]] = arr
            new_tbl: dict[str, Any] = {}
            arr.append(new_tbl)
            cur = new_tbl
            continue
        if line.startswith('[') and line.endswith(']'):
            parts = _split_toml_key_path(line[1:-1].strip())
            cur = root
            for part in parts:
                nxt = cur.get(part)
                if isinstance(nxt, list) and nxt and isinstance(nxt[-1], dict):
                    cur = nxt[-1]
                elif isinstance(nxt, dict):
                    cur = nxt
                else:
                    nxt = {}
                    cur[part] = nxt
                    cur = nxt
            continue
        kv = _split_toml_kv(line)
        if kv is not None:
            key_raw, val_raw = kv
            # F-6: Check for multi-line triple-quoted strings ("""...""" / '''...''') using raw unstripped line!
            raw_after_eq = lines[i - 1].split('=', 1)[1].lstrip() if '=' in lines[i - 1] else val_raw.strip()
            triple_delim = ''
            if raw_after_eq.startswith('"""'):
                triple_delim = '"""'
            elif raw_after_eq.startswith("'''"):
                triple_delim = "'''"
            if triple_delim:
                # Single-line triple-quoted string?
                close_pos = raw_after_eq.find(triple_delim, 3)
                if close_pos >= 3:
                    val_buf = raw_after_eq[: close_pos + 3]
                else:
                    buf_lines = [raw_after_eq]
                    while i < n:
                        raw_nxt = lines[i]
                        i += 1
                        cp = raw_nxt.find(triple_delim)
                        if cp >= 0:
                            buf_lines.append(raw_nxt[: cp + 3])
                            break
                        buf_lines.append(raw_nxt)
                    val_buf = '\n'.join(buf_lines)
            else:
                val_buf = val_raw.strip()
                depth = _toml_bracket_delta(val_buf)
                while depth > 0 and i < n:
                    nxt_line = _strip_toml_comment(lines[i]).strip()
                    i += 1
                    if not nxt_line:
                        continue
                    val_buf = f'{val_buf} {nxt_line}'
                    depth += _toml_bracket_delta(nxt_line)
            key_parts = _split_toml_key_path(key_raw.strip())
            _set_dotted_key(cur, key_parts, _parse_toml_value(val_buf))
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


def _parse_toml_bytes(raw_bytes: bytes) -> dict[str, Any] | None:
    text = raw_bytes.decode('utf-8')
    if tomllib is not None:
        data = tomllib.loads(text)
    else:
        data = _parse_toml_fallback(text)
    return data if isinstance(data, dict) else None


def load_config(force: bool = False) -> dict[str, Any]:
    """Load and cache `~/.config/kitty/kitty_mux.toml` (+ optional `kitty_mux.local.toml` overlay)."""
    global _CACHE, _CACHE_MTIME, _CACHE_LOCAL_MTIME, _CACHE_PATH
    path = get_config_path()
    local_path = get_local_config_path()
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = -1.0
    try:
        local_mtime = os.path.getmtime(local_path)
    except OSError:
        local_mtime = -1.0

    with _LOCK:
        if (
            not force
            and _CACHE is not None
            and _CACHE_PATH == path
            and _CACHE_MTIME == mtime
            and _CACHE_LOCAL_MTIME == local_mtime
        ):
            return _CACHE

    parsed: dict[str, Any] = {}
    if mtime >= 0.0:
        with suppress(Exception):
            with open(path, 'rb') as f:
                data = _parse_toml_bytes(f.read())
            if data is not None:
                parsed = data

    local_parsed: dict[str, Any] = {}
    if local_mtime >= 0.0:
        with suppress(Exception):
            with open(local_path, 'rb') as f:
                ldata = _parse_toml_bytes(f.read())
            if ldata is not None:
                local_parsed = ldata

    merged = _deep_merge(DEFAULT_CONFIG, parsed)
    if local_parsed:
        merged = _deep_merge(merged, local_parsed)
    with _LOCK:
        _CACHE = merged
        _CACHE_MTIME = mtime
        _CACHE_LOCAL_MTIME = local_mtime
        _CACHE_PATH = path
    return merged


def _safe_remote_host_cache_filename(host: str) -> str:
    clean = (host or '').strip().lower()
    if not clean or _is_local_host_name(clean):
        return ''
    safe = re.sub(r'[^a-z0-9._-]+', '_', clean).strip('.')
    if not safe or safe != clean or '..' in safe:
        digest = hashlib.sha256(clean.encode('utf-8')).hexdigest()[:12]
        prefix = (safe or 'host')[:48]
        return f'{prefix}_{digest}.toml'
    return f'{safe}.toml'


def _remote_host_cache_path(host: str) -> str:
    fname = _safe_remote_host_cache_filename(host)
    if not fname:
        return ''
    return os.path.join(get_remote_host_cache_dir(), fname)


def clear_remote_host_config_cache() -> None:
    """Clear in-memory caches for remote host configs (primarily for unit tests)."""
    with _REMOTE_HOST_CFG_LOCK:
        _REMOTE_HOST_CFG_CACHE.clear()
        _REMOTE_HOST_CFG_DISK_CACHE.clear()


def update_remote_host_config(host: str, raw_toml: str | None) -> bool:
    """Cache a remote host's `~/.config/kitty-mux/host.toml` in memory and on disk.

    Pass `raw_toml=None` when the remote host reports the file does not exist to
    evict any stale cached copy. Returns `True` iff the effective cache changed.
    """
    key = (host or '').strip().lower()
    if not key or _is_local_host_name(key):
        return False
    disk_path = _remote_host_cache_path(key)
    if raw_toml is None:
        removed = False
        with _REMOTE_HOST_CFG_LOCK:
            if key in _REMOTE_HOST_CFG_CACHE:
                _REMOTE_HOST_CFG_CACHE.pop(key, None)
                removed = True
            if disk_path:
                _REMOTE_HOST_CFG_DISK_CACHE.pop(disk_path, None)
        if disk_path:
            with suppress(OSError):
                os.unlink(disk_path)
                removed = True
        return removed

    if not isinstance(raw_toml, str):
        return False
    raw_bytes = raw_toml.encode('utf-8', errors='replace')
    if len(raw_bytes) > MAX_REMOTE_HOST_CONFIG_BYTES:
        return False

    with _REMOTE_HOST_CFG_LOCK:
        prev = _REMOTE_HOST_CFG_CACHE.get(key)
        if prev is not None and prev[0] == raw_toml:
            return False

    try:
        parsed = _parse_toml_bytes(raw_bytes)
    except Exception:
        return False
    if parsed is None:
        return False

    with _REMOTE_HOST_CFG_LOCK:
        _REMOTE_HOST_CFG_CACHE[key] = (raw_toml, parsed)

    if disk_path:
        with suppress(OSError):
            cache_dir = os.path.dirname(disk_path)
            os.makedirs(cache_dir, mode=0o700, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix='.hostcfg.', suffix='.tmp', dir=cache_dir)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, 'wb') as f:
                    f.write(raw_bytes)
                os.replace(tmp_path, disk_path)
                mtime = os.path.getmtime(disk_path)
                with _REMOTE_HOST_CFG_LOCK:
                    _REMOTE_HOST_CFG_DISK_CACHE[disk_path] = (mtime, parsed)
            except Exception:
                with suppress(OSError):
                    os.unlink(tmp_path)
    return True


def get_remote_host_config(host: str) -> dict[str, Any]:
    """Return cached parsed TOML dict for `host`'s remote `~/.config/kitty-mux/host.toml`."""
    raw_h = (host or '').strip()
    if not raw_h or _is_local_host_name(raw_h):
        return {}
    candidates = [raw_h.lower()]
    resolved = resolve_host_alias(raw_h).strip().lower()
    if resolved and resolved not in candidates:
        candidates.append(resolved)

    with _REMOTE_HOST_CFG_LOCK:
        for cand in candidates:
            hit = _REMOTE_HOST_CFG_CACHE.get(cand)
            if hit is not None:
                return hit[1]

    for cand in candidates:
        disk_path = _remote_host_cache_path(cand)
        if not disk_path:
            continue
        try:
            st = os.stat(disk_path)
        except OSError:
            continue
        if st.st_size > MAX_REMOTE_HOST_CONFIG_BYTES:
            continue
        with _REMOTE_HOST_CFG_LOCK:
            cached = _REMOTE_HOST_CFG_DISK_CACHE.get(disk_path)
            if cached is not None and cached[0] == st.st_mtime:
                return cached[1]
        with suppress(Exception):
            with open(disk_path, 'rb') as f:
                raw_bytes = f.read(MAX_REMOTE_HOST_CONFIG_BYTES + 1)
            if len(raw_bytes) <= MAX_REMOTE_HOST_CONFIG_BYTES:
                parsed = _parse_toml_bytes(raw_bytes)
                if parsed is not None:
                    with _REMOTE_HOST_CFG_LOCK:
                        _REMOTE_HOST_CFG_DISK_CACHE[disk_path] = (st.st_mtime, parsed)
                    return parsed
    return {}


def reload_config() -> dict[str, Any]:
    return load_config(force=True)


def feature_enabled(name: str, default: bool = True) -> bool:
    cfg = load_config()
    feats = cfg.get('features') or {}
    val = feats.get(name, default)
    return bool(val)


_ENV_NAME_RE = re.compile(r'\A[A-Za-z_][A-Za-z0-9_]{0,127}\Z')
_ENV_PAT_MAX_COUNT = 32
_ENV_PAT_MAX_LEN = 128
_ENV_VAR_MAX_COUNT = 16
_ENV_VAL_MAX_LEN = 512
_RESURRECT_CMD_MAX_LEN = 1024


def _has_env_control_chars(text: str) -> bool:
    for ch in text:
        o = ord(ch)
        if o < 0x20 or (0x7F <= o <= 0x9F) or (0xD800 <= o <= 0xDFFF) or ch in ('\u2028', '\u2029'):
            return True
    return False


def get_resurrect_preserve_env(cfg: dict[str, Any] | None = None) -> tuple[str, ...]:
    """Return validated `[resurrect].preserve_env` glob patterns (empty when disabled)."""
    rcfg = ((cfg if cfg is not None else load_config()).get('resurrect') or {})
    if not isinstance(rcfg, dict) or not bool(rcfg.get('enabled', True)):
        return ()
    raw = rcfg.get('preserve_env')
    if not isinstance(raw, (list, tuple)):
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        pat = item.strip()
        if not pat or len(pat) > _ENV_PAT_MAX_LEN or pat in seen:
            continue
        if any(ord(ch) <= 0x20 or ord(ch) >= 0x7F or ch == '=' for ch in pat):
            continue
        seen.add(pat)
        out.append(pat)
        if len(out) >= _ENV_PAT_MAX_COUNT:
            break
    return tuple(out)


def sanitize_env_map(
    raw_env: Any,
    *,
    patterns: tuple[str, ...] | list[str] | None = None,
) -> dict[str, str]:
    """Filter and validate a `{NAME: value}` mapping for safe POSIX shell propagation."""
    if not isinstance(raw_env, dict):
        return {}
    if patterns is not None and not patterns:
        return {}
    out: dict[str, str] = {}
    for k in sorted(k for k in raw_env if isinstance(k, str)):
        v = raw_env[k]
        if not isinstance(v, str) or not _ENV_NAME_RE.match(k):
            continue
        if patterns is not None and not any(fnmatch.fnmatchcase(k, p) for p in patterns):
            continue
        if len(v) > _ENV_VAL_MAX_LEN or _has_env_control_chars(v):
            continue
        out[k] = v
        if len(out) >= _ENV_VAR_MAX_COUNT:
            break
    return out


def _prepend_resurrect_env(cmd: str, env: Any, patterns: tuple[str, ...]) -> str:
    """Prefix `cmd` with shell-quoted `KEY=VAL` assignments matching `patterns`."""
    if not cmd or not patterns or not isinstance(env, dict):
        return cmd
    clean = sanitize_env_map(env, patterns=patterns)
    if not clean:
        return cmd
    prefix = ' '.join(f'{k}={shlex.quote(v)}' for k, v in clean.items())
    if len(prefix) + 1 + len(cmd) > _RESURRECT_CMD_MAX_LEN:
        return cmd
    return f'{prefix} {cmd}'


def format_safe_resurrect_argv(argv: list[str] | tuple[str, ...]) -> str:
    """Safely shell-quote a lossless argv sequence from ``/proc/<pid>/cmdline`` (P0-9)."""
    if not argv:
        return ''
    cleaned: list[str] = []
    for tok in argv:
        if not isinstance(tok, str) or '\x00' in tok or '\n' in tok or '\r' in tok:
            return ''
        cleaned.append(tok)
    if not cleaned or not cleaned[0] or cleaned[0].startswith(('/tmp/', '/var/tmp/')):
        return ''
    joined = ' '.join(shlex.quote(tok) for tok in cleaned)
    if len(joined) > 512:
        return ''
    return joined


_SCRIPT_INTERPRETER_COMMS = frozenset((
    'sh', 'bash', 'dash', 'zsh', 'ksh', 'fish',
    'python', 'python3', 'node', 'ruby', 'perl',
))


def _expand_resurrect_override(
    template: str,
    argv: list[str] | tuple[str, ...] | None,
    *,
    comm_base: str = '',
    argv0_base: str = '',
    matched_regex: str = '',
) -> str:
    """Expand an optional ``{args}`` placeholder in a ``[resurrect.overrides]`` value.

    P0-9 safety: ``argv[1:]`` is ONLY forwarded when captured losslessly via NUL-split
    ``argv`` (each token individually quoted with ``shlex.quote`` and control-char
    validated). When a script interpreter (e.g. ``bash``) was invoked via ``exec -a``
    or a ``re:`` override matching the script path in ``argv[1]``, the interpreter's
    script path token is stripped so only user arguments are forwarded.
    """
    val = (template or '').strip()
    if not val or '{args}' not in val:
        return val
    safe_args = ''
    if argv and isinstance(argv, (list, tuple)) and len(argv) > 1:
        extra = list(argv[1:])
        comm_l = (comm_base or '').lower()
        argv0_l = (argv0_base or '').lower()
        if (
            extra
            and isinstance(extra[0], str)
            and extra[0]
            and not extra[0].startswith('-')
            and (comm_l in _SCRIPT_INTERPRETER_COMMS or comm_l.startswith('python3.'))
        ):
            is_script_tok = '/' in extra[0] or extra[0].endswith(('.sh', '.py', '.js', '.mjs', '.rb', '.pl'))
            re_hits_script = False
            if matched_regex:
                with suppress(re.error):
                    re_hits_script = bool(re.search(matched_regex, extra[0]))
            if is_script_tok and ((argv0_l and argv0_l != comm_l) or re_hits_script):
                extra = extra[1:]
        cleaned: list[str] = []
        valid = True
        for tok in extra:
            if not isinstance(tok, str) or '\x00' in tok or '\n' in tok or '\r' in tok:
                valid = False
                break
            cleaned.append(tok)
        if valid and cleaned:
            joined = ' '.join(shlex.quote(tok) for tok in cleaned)
            if len(joined) <= 512:
                safe_args = joined
    expanded = val.replace('{args}', safe_args).strip()
    while '  ' in expanded:
        expanded = expanded.replace('  ', ' ')
    if len(expanded) > 512:
        fallback = val.replace('{args}', '').strip()
        while '  ' in fallback:
            fallback = fallback.replace('  ', ' ')
        return fallback
    return expanded


def resolve_resurrect_command(
    comm: str,
    cmdline: str = '',
    *,
    argv: list[str] | tuple[str, ...] | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """Match a pane's foreground ``(comm, cmdline, argv)`` against ``[resurrect]`` allowlist/overrides.

    P0-9 safety: full arguments are ONLY re-emitted when captured losslessly via
    NUL-split ``argv`` (and quoted with ``shlex.quote`` per element). When only a
    lossy ``ps args`` string is available, falls back strictly to bare ``argv0`` /
    ``comm`` so ``aider --message "a; touch x"`` can NEVER execute two commands.
    Matching entries from ``env`` (when ``[resurrect].preserve_env`` is configured)
    are prepended as ``shlex.quote``-escaped ``KEY=VAL`` POSIX assignments.
    """
    cfg = load_config()
    rcfg = cfg.get('resurrect') or {}
    if not bool(rcfg.get('enabled', True)):
        return ''
    overrides = rcfg.get('overrides') or {}
    allowlist = {str(c).strip() for c in (rcfg.get('commands') or ()) if str(c).strip()}
    env_patterns = get_resurrect_preserve_env(cfg)

    comm_base = os.path.basename((comm or '').strip().lstrip('-'))
    raw_cmd = (cmdline or '').strip()
    argv0_raw = ''
    argv0_base = ''
    if argv and isinstance(argv, (list, tuple)) and isinstance(argv[0], str) and argv[0]:
        argv0_raw = argv[0]
        argv0_base = os.path.basename(argv0_raw.lstrip('-'))
    elif raw_cmd:
        first_tok = raw_cmd.split(None, 1)[0]
        argv0_raw = first_tok
        argv0_base = os.path.basename(first_tok.lstrip('-'))

    match_text = ' '.join(argv) if (argv and all(isinstance(x, str) for x in argv)) else raw_cmd
    resolved = ''

    if isinstance(overrides, dict):
        for cand in (comm_base, argv0_base):
            if cand and cand in overrides:
                val = _expand_resurrect_override(
                    str(overrides[cand] or ''),
                    argv,
                    comm_base=comm_base,
                    argv0_base=argv0_base,
                )
                if val:
                    resolved = val
                    break
        if not resolved and match_text:
            for k, v in overrides.items():
                ks = str(k or '')
                if ks.startswith('re:') and len(ks) > 3:
                    pat = ks[3:]
                    with suppress(re.error):
                        if re.search(pat, match_text):
                            val = _expand_resurrect_override(
                                str(v or ''),
                                argv,
                                comm_base=comm_base,
                                argv0_base=argv0_base,
                                matched_regex=pat,
                            )
                            if val:
                                resolved = val
                                break

    if not resolved and argv0_base and argv0_base in allowlist:
        if argv:
            safe_joined = format_safe_resurrect_argv(argv)
            if safe_joined:
                resolved = safe_joined
        if not resolved:
            resolved = argv0_base

    if not resolved and comm_base and comm_base in allowlist:
        resolved = comm_base

    if not resolved:
        return ''
    return _prepend_resurrect_env(resolved, env, env_patterns)


_PREFILL_IGNORE_SHELLS = frozenset((
    'sh', 'bash', 'zsh', 'fish', 'dash', 'ksh', 'csh', 'tcsh', 'login', 'zmx',
))


def resolve_prefill_command(
    comm: str,
    cmdline: str = '',
    *,
    env: dict[str, str] | None = None,
) -> str:
    """Return a safe shell-prompt prefill command for non-allowlisted foreground processes."""
    cfg = load_config()
    rcfg = cfg.get('resurrect') or {}
    if not bool(rcfg.get('enabled', True)) or not bool(rcfg.get('prefill_unlisted', True)):
        return ''
    comm_base = os.path.basename((comm or '').strip().lstrip('-')).lower()
    raw_cmd = (cmdline or '').strip()
    if not raw_cmd or '\n' in raw_cmd or '\r' in raw_cmd or len(raw_cmd) > 512:
        return ''
    first_tok = raw_cmd.split(None, 1)[0]
    argv0_base = os.path.basename(first_tok.lstrip('-')).lower()
    if comm_base in _PREFILL_IGNORE_SHELLS or argv0_base in _PREFILL_IGNORE_SHELLS:
        return ''
    # Ephemeral temp binaries won't exist after a reboot
    if first_tok.startswith(('/tmp/', '/var/tmp/')):
        return ''
    return _prepend_resurrect_env(raw_cmd, env, get_resurrect_preserve_env(cfg))


def display_host_alias(host: str) -> str:
    h = (host or '').strip()
    if not h:
        return ''
    aliases = (load_config().get('statusbar') or {}).get('host_aliases') or {}
    if isinstance(aliases, dict) and h in aliases:
        return str(aliases[h]).strip()
    return h


def _match_host_table(table: Any, host: str, alias: str = '') -> str:
    if not isinstance(table, dict):
        return ''
    cands = [c for c in ((host or '').strip(), (alias or '').strip()) if c]
    if not cands:
        cands = ['local']
    for cand in cands:
        if cand in table:
            val = str(table[cand] or '').strip()
            if val:
                return val
    for pat, raw_val in table.items():
        p = str(pat or '').strip()
        val = str(raw_val or '').strip()
        if not p or not val:
            continue
        for cand in cands:
            if fnmatch.fnmatch(cand, p):
                return val
    return ''


def resolve_link_picker_command(host: str, alias: str = '') -> str:
    """Resolve per-host link picker command template from `[link_picker.hosts]`."""
    cfg = load_config()
    lcfg = cfg.get('link_picker') or {}
    eff_alias = alias or display_host_alias(host)
    return _match_host_table(lcfg.get('hosts'), host, eff_alias)


def resolve_link_picker_mode(host: str, alias: str = '') -> str:
    """Resolve link picker launch mode (`background` or `overlay`) for `host`."""
    cfg = load_config()
    lcfg = cfg.get('link_picker') or {}
    eff_alias = alias or display_host_alias(host)
    matched = _match_host_table(lcfg.get('modes'), host, eff_alias).lower()
    if matched in ('overlay', 'background'):
        return matched
    default_mode = str(lcfg.get('mode', 'background') or 'background').strip().lower()
    return default_mode if default_mode in ('overlay', 'background') else 'background'


def get_link_picker_fallback() -> str:
    """Return link picker fallback for unmatched hosts (`builtin`, `hints`, or `none`)."""
    cfg = load_config()
    lcfg = cfg.get('link_picker') or {}
    val = str(lcfg.get('fallback', 'builtin') or 'none').strip().lower()
    return val if val in ('builtin', 'hints', 'none') else 'builtin'


def resolve_transport(host: str, alias: str = '') -> str:
    """Resolve pane transport mode (`ssh` or `mux`) for `host` from `[transport]` config."""
    cfg = load_config()
    tcfg = cfg.get('transport') or {}
    eff_alias = alias or display_host_alias(host)
    matched = _match_host_table(tcfg.get('hosts'), host, eff_alias).lower()
    if matched in ('ssh', 'mux'):
        return matched
    default_mode = str(tcfg.get('default', 'ssh') or 'ssh').strip().lower()
    return default_mode if default_mode in ('ssh', 'mux') else 'ssh'


_MUX_OPT_SPEC: dict[str, tuple[str, float]] = {
    'ping_interval': ('float', 0.0),
    'ping_timeout': ('float', 0.1),
    'ping_max_misses': ('int', 1),
    'ping_kill': ('bool', 0),
    'server_alive_interval': ('int', 0),
    'server_alive_count_max': ('int', 1),
    'connect_timeout': ('int', 1),
    'auto_reconnect_max_secs': ('float', 0.0),
    'auth_fail_pause_after': ('int', 0),
    'latency_warn_ms': ('int', 10),
    'latency_degraded_ms': ('int', 20),
    'latency_spike_ratio': ('float', 1.1),
    'latency_burst_interval': ('float', 0.0),
    'latency_notify': ('bool', 0),
    'latency_notify_cooldown': ('float', 0.0),
}


def ssh_latency_mode(cfg: dict[str, Any] | None = None) -> str:
    """Resolve `[statusbar] ssh_latency` display mode (`'degraded'`, `'always'`, or `'off'`)."""
    raw = cfg if cfg is not None else load_config()
    sb = raw.get('statusbar') if isinstance(raw, dict) else None
    val = str((sb or {}).get('ssh_latency', 'degraded') or 'degraded').strip().lower()
    if val in ('degraded', 'always', 'off'):
        return val
    return 'degraded'


def _coerce_mux_opts(raw: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, (kind, lo) in _MUX_OPT_SPEC.items():
        if key not in raw:
            continue
        val = raw[key]
        if kind == 'bool':
            if isinstance(val, bool):
                out[key] = val
        elif kind == 'int':
            if isinstance(val, bool):
                continue
            with suppress(TypeError, ValueError):
                iv = int(val)
                if iv >= int(lo):
                    out[key] = iv
        elif kind == 'float':
            if isinstance(val, bool):
                continue
            with suppress(TypeError, ValueError):
                fv = float(val)
                if fv >= float(lo):
                    out[key] = fv
    return out


def resolve_mux_tunnel_options(host: str, alias: str = '') -> dict[str, Any]:
    """Resolve optional per-host mux tunnel tuning from `[transport.mux]` and `[transport.mux.<host>]`.

    Returns only keys explicitly configured (so callers fall back to their own defaults).
    """
    cfg = load_config()
    mcfg = (cfg.get('transport') or {}).get('mux')
    if not isinstance(mcfg, dict):
        return {}
    out = _coerce_mux_opts(mcfg)

    eff_alias = alias or display_host_alias(host)
    cands = [c for c in ((host or '').strip(), (eff_alias or '').strip()) if c]
    if not cands:
        return out

    # Exact host/alias match first
    matched_tbl: dict[str, Any] | None = None
    for cand in cands:
        sub = mcfg.get(cand)
        if isinstance(sub, dict):
            matched_tbl = sub
            break
    # Fallback to fnmatch glob pattern
    if matched_tbl is None:
        for pat, sub in mcfg.items():
            if not isinstance(sub, dict):
                continue
            p = str(pat or '').strip()
            if not p:
                continue
            if any(fnmatch.fnmatch(cand, p) for cand in cands):
                matched_tbl = sub
                break
    if matched_tbl is not None:
        out.update(_coerce_mux_opts(matched_tbl))
    return out


def resolve_open_url_program(url: str, host: str = '', alias: str = '') -> list[str] | None:
    """Resolve opener program argv for `(url, host)` from `[open_url]` config."""
    cfg = load_config()
    ocfg = cfg.get('open_url') or {}
    chosen = ''

    url_pats = ocfg.get('url_patterns') or {}
    if url and isinstance(url_pats, dict):
        for pat, raw_val in url_pats.items():
            p = str(pat or '').strip()
            val = str(raw_val or '').strip()
            if not p or not val:
                continue
            with suppress(re.error):
                if re.search(p, url, re.IGNORECASE):
                    chosen = val
                    break

    if not chosen:
        eff_alias = alias or display_host_alias(host)
        chosen = _match_host_table(ocfg.get('hosts'), host or 'local', eff_alias)

    if not chosen:
        chosen = str(ocfg.get('default') or '').strip()

    if not chosen:
        return None
    try:
        argv = shlex.split(chosen)
    except ValueError:
        return None
    if not argv:
        return None
    if argv[0].startswith('~'):
        argv[0] = os.path.expanduser(argv[0])
    return argv


def resolve_host_alias(host_or_alias: str) -> str:
    """Resolve a `[statusbar.host_aliases]` display alias back to its SSH hostname (or return as-is)."""
    raw = (host_or_alias or '').strip()
    if not raw or raw.lower() == 'local':
        return raw
    cfg = load_config()
    aliases = (cfg.get('statusbar') or {}).get('host_aliases') or {}
    if isinstance(aliases, dict):
        low = raw.lower()
        for full_host, short_alias in aliases.items():
            fh = str(full_host or '').strip()
            sa = str(short_alias or '').strip()
            if fh and sa and sa.lower() == low:
                return fh
    return raw


_GOTO_RESERVED_KEYS = frozenset(('hosts', 'workspaces'))


def _is_local_host_name(host: str) -> bool:
    low = (host or '').strip().lower()
    return not low or low in ('local', 'localhost')


def _parse_goto_scope_selector(selector: str) -> tuple[str, str]:
    """Split a `[goto.hosts.<selector>]` key into `(host_pattern, workspace)`."""
    raw = (selector or '').strip()
    if not raw:
        return ('', '')
    if ':' in raw and not raw.startswith('['):
        host_pat, ws_pat = raw.split(':', 1)
        return (host_pat.strip(), ws_pat.strip())
    return (raw, '')


def _match_goto_host_pattern(host: str, pattern: str) -> tuple[int, int]:
    """Match `host` against a `[goto]` host pattern, returning `(tier, specificity)` (`0` = no match)."""
    pat = (pattern or '').strip()
    if not pat:
        return (0, 0)
    h = (host or '').strip()
    if _is_local_host_name(pat):
        return (2, len('local')) if _is_local_host_name(h) else (0, 0)
    if _is_local_host_name(h):
        return (0, 0)
    alias = display_host_alias(h).strip()
    low_pat = pat.lower()
    if any(ch in pat for ch in ('*', '?', '[')):
        if fnmatch.fnmatchcase(h.lower(), low_pat) or (alias and fnmatch.fnmatchcase(alias.lower(), low_pat)):
            non_wild = sum(1 for ch in pat if ch not in '*?[]')
            return (1, non_wild)
        return (0, 0)
    resolved = resolve_host_alias(pat).strip()
    if h.lower() in (low_pat, resolved.lower()) or (alias and alias.lower() == low_pat):
        return (2, len(pat))
    return (0, 0)


def _match_goto_scope(
    selector: str,
    host: str,
    workspaces: list[str] | tuple[str, ...] | set[str] | frozenset[str] = (),
) -> tuple[int, int, int] | None:
    """Return `(ws_tier, host_tier, host_spec)` if `selector` matches `(host, workspaces)`, else `None`."""
    sel_host, sel_ws = _parse_goto_scope_selector(selector)
    if not sel_host and not sel_ws:
        return None
    if sel_host:
        host_tier, host_spec = _match_goto_host_pattern(host, sel_host)
        if host_tier == 0:
            return None
    else:
        host_tier, host_spec = (0, 0)
    ws_tier = 0
    if sel_ws:
        ws_set = {str(w).strip().lower() for w in (workspaces or ()) if str(w).strip()}
        if sel_ws.lower() not in ws_set:
            return None
        ws_tier = 1
    return (ws_tier, host_tier, host_spec)


def _is_goto_disabled(raw: Any) -> bool:
    if raw is False or raw is None:
        return True
    if isinstance(raw, str):
        return not raw.strip()
    if isinstance(raw, dict):
        return raw.get('disabled') is True
    return False


def _normalize_goto_entry(
    key: str,
    raw: Any,
    *,
    default_host: str = '',
    default_workspace: str = '',
    allow_action: bool = True,
    pin_host: str = '',
) -> dict[str, Any] | None:
    k = str(key or '').strip()
    if not k or _is_goto_disabled(raw):
        return None
    if isinstance(raw, str):
        if not allow_action:
            return None
        act = raw.strip()
        if not act:
            return None
        return {
            'key': k,
            'icon': '',
            'title_regex': '',
            'cwd_regex': '',
            'label': act,
            'action': act,
            'cmd': '',
            'host': '',
            'launch_type': 'tab',
            'cwd': '',
            'workspace': '',
        }
    if not isinstance(raw, dict):
        return None
    icon = str(raw.get('icon') or '').strip()
    title_regex = str(raw.get('title_regex') or '').strip()
    cwd_regex = str(raw.get('cwd_regex') or '').strip()
    action = str(raw.get('action') or '').strip() if allow_action else ''
    cmd = str(raw.get('cmd') or '').strip()
    if pin_host:
        host = pin_host.strip()
    elif 'host' in raw:
        host = str(raw.get('host') or '').strip()
    else:
        host = '' if action else (default_host or '').strip()
    cwd = str(raw.get('cwd') or '').strip()
    if 'workspace' in raw:
        workspace = str(raw.get('workspace') or '').strip()
    else:
        workspace = '' if action else (default_workspace or '').strip()
    ltype = str(raw.get('launch_type') or raw.get('type') or 'tab').strip().lower()
    if ltype not in ('tab', 'overlay'):
        ltype = 'tab'
    label = str(raw.get('label') or '').strip() or action or icon or k
    if not (icon or title_regex or cwd_regex or action or cmd):
        return None
    return {
        'key': k,
        'icon': icon,
        'title_regex': title_regex,
        'cwd_regex': cwd_regex,
        'label': label,
        'action': action,
        'cmd': cmd,
        'host': host,
        'launch_type': ltype,
        'cwd': cwd,
        'workspace': workspace,
    }


def _normalize_goto_contexts(
    host: str = '',
    workspaces: list[str] | tuple[str, ...] | set[str] | frozenset[str] = (),
    os_window_contexts: Any = None,
) -> list[tuple[str, set[str]]]:
    out: list[tuple[str, set[str]]] = []
    if os_window_contexts:
        for item in os_window_contexts:
            ctx_h = ''
            ctx_ws_raw: Any = ()
            if isinstance(item, dict):
                ctx_h = str(item.get('host') or '').strip()
                ctx_ws_raw = item.get('workspaces') or ()
            elif isinstance(item, (list, tuple)) and len(item) >= 1:
                ctx_h = str(item[0] or '').strip()
                ctx_ws_raw = item[1] if len(item) >= 2 else ()
            elif isinstance(item, str):
                ctx_h = item.strip()
            if isinstance(ctx_ws_raw, str):
                ws_set = {ctx_ws_raw.strip().lower()} if ctx_ws_raw.strip() else set()
            elif isinstance(ctx_ws_raw, (list, tuple, set, frozenset)):
                ws_set = {str(w).strip().lower() for w in ctx_ws_raw if str(w).strip()}
            else:
                ws_set = set()
            if ctx_h or ws_set:
                out.append((ctx_h or 'local', ws_set))
    elif host or workspaces:
        ws_set = (
            {workspaces.strip().lower()}
            if isinstance(workspaces, str) and workspaces.strip()
            else {str(w).strip().lower() for w in (workspaces or ()) if str(w).strip()}
        )
        out.append(((host or '').strip() or 'local', ws_set))
    return out


def _apply_remote_goto_for_context(
    out: dict[str, dict[str, Any]],
    ctx_host: str,
    ctx_ws: set[str],
) -> None:
    if not ctx_host or _is_local_host_name(ctx_host):
        return
    rcfg = get_remote_host_config(ctx_host)
    if not isinstance(rcfg, dict):
        return
    rgoto = rcfg.get('goto')
    if not isinstance(rgoto, dict):
        return
    for k, v in rgoto.items():
        ks = str(k or '').strip()
        if not ks or ks in _GOTO_RESERVED_KEYS:
            continue
        if _is_goto_disabled(v):
            out.pop(ks, None)
            continue
        norm = _normalize_goto_entry(
            ks,
            v,
            default_host=ctx_host,
            allow_action=False,
            pin_host=ctx_host,
        )
        if norm is not None:
            out[norm['key']] = norm

    raw_ws = rgoto.get('workspaces')
    if ctx_ws and isinstance(raw_ws, dict):
        for ws_key, ws_table in raw_ws.items():
            ws_clean = str(ws_key or '').strip()
            if not ws_clean or ws_clean.lower() not in ctx_ws or not isinstance(ws_table, dict):
                continue
            for k, v in ws_table.items():
                ks = str(k or '').strip()
                if not ks:
                    continue
                if _is_goto_disabled(v):
                    out.pop(ks, None)
                    continue
                norm = _normalize_goto_entry(
                    ks,
                    v,
                    default_host=ctx_host,
                    default_workspace=ws_clean,
                    allow_action=False,
                    pin_host=ctx_host,
                )
                if norm is not None:
                    out[norm['key']] = norm


def get_goto_entries(
    *,
    host: str = '',
    workspaces: list[str] | tuple[str, ...] | set[str] | frozenset[str] = (),
    os_window_contexts: Any = None,
) -> dict[str, dict[str, Any]]:
    """Return ordered `[goto]` jump-table entries merged as:
    local global `[goto]` -> remote `~/.config/kitty-mux/host.toml` -> local `[goto.hosts.<selector>]`.
    """
    cfg = load_config()
    raw_goto = cfg.get('goto')
    out: dict[str, dict[str, Any]] = {}
    if isinstance(raw_goto, dict):
        for k, v in raw_goto.items():
            ks = str(k or '').strip()
            if not ks or ks in _GOTO_RESERVED_KEYS:
                continue
            norm = _normalize_goto_entry(ks, v)
            if norm is not None:
                out[norm['key']] = norm

    contexts = _normalize_goto_contexts(host=host, workspaces=workspaces, os_window_contexts=os_window_contexts)
    if contexts:
        # Apply remote host.toml configs from lowest-priority context to primary context.
        for ctx_host, ctx_ws in reversed(contexts):
            _apply_remote_goto_for_context(out, ctx_host, ctx_ws)

    raw_hosts = raw_goto.get('hosts') if isinstance(raw_goto, dict) else None
    if contexts and isinstance(raw_hosts, dict):
        matched_scopes: list[tuple[tuple[int, int, int, int, int], str, dict[str, Any]]] = []
        for sel_idx, (raw_sel, raw_table) in enumerate(raw_hosts.items()):
            if not isinstance(raw_table, dict):
                continue
            sel_str = str(raw_sel or '').strip()
            if not sel_str:
                continue
            best_prec: tuple[int, int, int, int, int] | None = None
            for ctx_idx, (ctx_host, ctx_ws) in enumerate(contexts):
                m = _match_goto_scope(sel_str, ctx_host, ctx_ws)
                if m is not None:
                    ws_tier, host_tier, host_spec = m
                    cand_prec = (-ctx_idx, ws_tier, host_tier, host_spec, sel_idx)
                    if best_prec is None or cand_prec > best_prec:
                        best_prec = cand_prec
            if best_prec is not None:
                matched_scopes.append((best_prec, sel_str, raw_table))

        matched_scopes.sort(key=lambda item: item[0])
        for _prec, sel_str, raw_table in matched_scopes:
            sel_host, sel_ws = _parse_goto_scope_selector(sel_str)
            for k, v in raw_table.items():
                ks = str(k or '').strip()
                if not ks:
                    continue
                if _is_goto_disabled(v):
                    out.pop(ks, None)
                    continue
                norm = _normalize_goto_entry(ks, v, default_host=sel_host, default_workspace=sel_ws)
                if norm is not None:
                    out[norm['key']] = norm
    return out


def get_goto_entry(
    key: str,
    *,
    host: str = '',
    workspaces: list[str] | tuple[str, ...] | set[str] | frozenset[str] = (),
    os_window_contexts: Any = None,
) -> dict[str, Any] | None:
    """Look up a `[goto]` entry by key (exact match first, then lowercase fallback for single uppercase keys)."""
    k = (key or '').strip()
    if not k:
        return None
    entries = get_goto_entries(host=host, workspaces=workspaces, os_window_contexts=os_window_contexts)
    hit = entries.get(k)
    if hit is not None:
        return hit
    if len(k) == 1 and k.isupper():
        return entries.get(k.lower())
    return None


def _normalize_hotkeys_source(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, str):
        p = raw.strip()
        if not p:
            return None
        return {
            'path': os.path.expanduser(p),
            'exclude_sections': [],
            'auto_tabs': {},
            'tab_aliases': {},
        }
    if not isinstance(raw, dict):
        return None
    p = str(raw.get('path') or '').strip()
    if not p:
        return None
    raw_excl = raw.get('exclude_sections')
    excl: list[str] = []
    if isinstance(raw_excl, (list, tuple)):
        excl = [str(x).strip() for x in raw_excl if str(x).strip()]
    elif isinstance(raw_excl, str) and raw_excl.strip():
        excl = [raw_excl.strip()]
    raw_auto = raw.get('auto_tabs')
    auto_tabs: dict[str, str] = {}
    if isinstance(raw_auto, dict):
        for k, v in raw_auto.items():
            ks = str(k or '').strip()
            vs = str(v or '').strip()
            if ks and vs:
                auto_tabs[ks] = vs
    raw_aliases = raw.get('tab_aliases')
    tab_aliases: dict[str, str] = {}
    if isinstance(raw_aliases, dict):
        for k, v in raw_aliases.items():
            ks = str(k or '').strip()
            vs = str(v or '').strip()
            if ks and vs:
                tab_aliases[ks] = vs
    return {
        'path': os.path.expanduser(p),
        'exclude_sections': excl,
        'auto_tabs': auto_tabs,
        'tab_aliases': tab_aliases,
    }


def get_hotkeys_sources() -> list[dict[str, Any]]:
    """Return normalized external Markdown cheatsheet sources from `[[hotkeys.sources]]`."""
    cfg = load_config()
    hcfg = cfg.get('hotkeys') or {}
    raw_sources = hcfg.get('sources')
    if not isinstance(raw_sources, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_sources:
        norm = _normalize_hotkeys_source(item)
        if norm is not None:
            out.append(norm)
    return out


DEFAULT_CTL_CROSS_HOST_OPS: frozenset[str] = frozenset((
    'hosts',
    'ping',
    'ls',
    'capture',
    'send',
    'wait',
    'screenshot',
))

ALL_CTL_CROSS_HOST_OPS: frozenset[str] = DEFAULT_CTL_CROSS_HOST_OPS | frozenset((
    'focus',
    'new_tab',
    'split',
    'overlay',
    'close',
    'set_var',
))


def _normalize_ctl_op_name(raw: str) -> str:
    return (raw or '').strip().lower().replace('-', '_')


def _parse_ctl_ops_spec(raw: Any, default_ops: frozenset[str]) -> frozenset[str]:
    if raw is None:
        return default_ops
    items: list[str] = []
    if isinstance(raw, str):
        s = raw.strip()
        if s:
            items = [s]
    elif isinstance(raw, (list, tuple)):
        items = [str(x).strip() for x in raw if str(x).strip()]
    else:
        return default_ops
    if not items:
        return default_ops
    out: set[str] = {'hosts', 'ping'}
    for item in items:
        norm = _normalize_ctl_op_name(item)
        if norm in ('*', 'all'):
            return ALL_CTL_CROSS_HOST_OPS
        if norm in ALL_CTL_CROSS_HOST_OPS:
            out.add(norm)
    return frozenset(out)


def _normalize_ctl_target_list(raw: Any) -> list[str]:
    if isinstance(raw, str):
        s = raw.strip()
        return [s] if s else []
    if isinstance(raw, (list, tuple)):
        return [str(x).strip() for x in raw if str(x).strip()]
    return []


def _ctl_rule_for_source(source_host: str, ctl_cfg: dict[str, Any]) -> tuple[list[str], frozenset[str]] | None:
    """Return `(target_patterns, allowed_ops)` for `source_host`, or None if denied."""
    src = 'local' if (not source_host or source_host.strip().lower() == 'local') else source_host.strip()
    base_ops = _parse_ctl_ops_spec(ctl_cfg.get('allow_ops'), DEFAULT_CTL_CROSS_HOST_OPS)
    allow_hosts = ctl_cfg.get('allow_hosts')
    matched_entry: Any = None
    has_match = False

    if isinstance(allow_hosts, dict):
        alias = '' if src == 'local' else display_host_alias(src)
        cands = [src]
        if alias and alias != src:
            cands.append(alias)
        # Exact match first (matching hostname or display alias)
        for cand in cands:
            if cand in allow_hosts:
                matched_entry = allow_hosts[cand]
                has_match = True
                break
        if not has_match:
            for key, val in allow_hosts.items():
                k = str(key or '').strip()
                if not k:
                    continue
                if src == 'local' and k.lower() == 'local':
                    matched_entry = val
                    has_match = True
                    break
                resolved_k = resolve_host_alias(k)
                if resolved_k and resolved_k == src:
                    matched_entry = val
                    has_match = True
                    break
        # Glob pattern match fallback (skip '*' for local unless no specific local rule)
        if not has_match:
            for key, val in allow_hosts.items():
                k = str(key or '').strip()
                if not k or ('*' not in k and '?' not in k and '[' not in k):
                    continue
                if src == 'local' and k == '*':
                    continue
                if any(fnmatch.fnmatch(cand, k) for cand in cands):
                    matched_entry = val
                    has_match = True
                    break

    if not has_match:
        # Local callers may target any host by default; remote callers are denied by default.
        if src == 'local':
            return (['*'], base_ops)
        return None

    if isinstance(matched_entry, dict):
        raw_targets = matched_entry.get('targets')
        if raw_targets is None:
            raw_targets = matched_entry.get('hosts')
        targets = _normalize_ctl_target_list(raw_targets)
        raw_ops = matched_entry.get('ops')
        if raw_ops is None:
            raw_ops = matched_entry.get('allow_ops')
        ops = _parse_ctl_ops_spec(raw_ops, base_ops)
        return (targets, ops)

    targets = _normalize_ctl_target_list(matched_entry)
    return (targets, base_ops)


def _ctl_target_matches_patterns(target_host: str, patterns: list[str]) -> bool:
    dst = 'local' if (not target_host or target_host.strip().lower() == 'local') else target_host.strip()
    alias = '' if dst == 'local' else display_host_alias(dst)
    cands = [dst]
    if alias and alias != dst:
        cands.append(alias)
    for raw_pat in patterns:
        pat = (raw_pat or '').strip()
        if not pat:
            continue
        if pat == '*':
            return True
        if pat.lower() == 'local' and dst == 'local':
            return True
        if any(cand == pat or fnmatch.fnmatch(cand, pat) for cand in cands):
            return True
        resolved_pat = resolve_host_alias(pat)
        if resolved_pat and resolved_pat == dst:
            return True
    return False


def check_ctl_cross_host_policy(source_host: str, target_host: str, op: str) -> tuple[bool, str]:
    """Check whether `source_host` is permitted to invoke `op` against `target_host`."""
    src = 'local' if (not source_host or source_host.strip().lower() == 'local') else source_host.strip()
    dst = 'local' if (not target_host or target_host.strip().lower() == 'local') else target_host.strip()
    norm_op = _normalize_ctl_op_name(op)
    if norm_op == 'signal':
        return (False, "op 'signal' is strictly local-only")
    if src == dst:
        return (True, '')
    cfg = load_config()
    ctl_cfg = cfg.get('ctl')
    if not isinstance(ctl_cfg, dict):
        ctl_cfg = {}
    rule = _ctl_rule_for_source(src, ctl_cfg)
    if rule is None:
        return (
            False,
            f'cross-host access from {src!r} to {dst!r} is not allowed '
            f'(configure [ctl.allow_hosts] in kitty_mux.toml)',
        )
    targets, allowed_ops = rule
    if not _ctl_target_matches_patterns(dst, targets):
        return (
            False,
            f'cross-host access from {src!r} to {dst!r} is not allowed '
            f'(configure [ctl.allow_hosts] in kitty_mux.toml)',
        )
    if norm_op not in allowed_ops:
        return (
            False,
            f'cross-host op {norm_op!r} from {src!r} to {dst!r} is not allowed '
            f'(add {norm_op!r} to [ctl] allow_ops in kitty_mux.toml)',
        )
    return (True, '')


def is_ctl_cross_host_allowed(source_host: str, target_host: str, op: str) -> bool:
    ok, _reason = check_ctl_cross_host_policy(source_host, target_host, op)
    return ok


def ctl_allowed_ops_for_target(source_host: str, target_host: str) -> list[str]:
    """Return sorted allowed cross-host ops for `(source_host, target_host)`, or [] if denied."""
    src = 'local' if (not source_host or source_host.strip().lower() == 'local') else source_host.strip()
    dst = 'local' if (not target_host or target_host.strip().lower() == 'local') else target_host.strip()
    if src == dst:
        return sorted(ALL_CTL_CROSS_HOST_OPS)
    cfg = load_config()
    ctl_cfg = cfg.get('ctl')
    if not isinstance(ctl_cfg, dict):
        ctl_cfg = {}
    rule = _ctl_rule_for_source(src, ctl_cfg)
    if rule is None:
        return []
    targets, allowed_ops = rule
    if not _ctl_target_matches_patterns(dst, targets):
        return []
    return sorted(allowed_ops)


def ctl_configured_target_hosts(source_host: str) -> list[str]:
    """Return concrete (non-glob) target hosts configured for `source_host` in `[ctl.allow_hosts]`."""
    cfg = load_config()
    ctl_cfg = cfg.get('ctl')
    if not isinstance(ctl_cfg, dict):
        ctl_cfg = {}
    rule = _ctl_rule_for_source(source_host, ctl_cfg)
    if rule is None:
        return []
    targets, _ops = rule
    out: list[str] = []
    seen: set[str] = set()
    for pat in targets:
        p = (pat or '').strip()
        if not p or '*' in p or '?' in p or '[' in p:
            continue
        resolved = 'local' if p.lower() == 'local' else resolve_host_alias(p)
        if resolved and resolved not in seen:
            seen.add(resolved)
            out.append(resolved)
    return out


_DURATION_TOKEN_RE = re.compile(r'(\d+)\s*([smhd]?)', re.IGNORECASE)
_DURATION_FULL_RE = re.compile(r'^(?:\d+\s*[smhd]\s*)+$', re.IGNORECASE)
_DURATION_UNITS_SECS: dict[str, int] = {
    '': 1,
    's': 1,
    'm': 60,
    'h': 3600,
    'd': 86400,
}

DEFAULT_TUNNEL_TTL_SECS = 3600
DEFAULT_TUNNEL_MAX_TTL_SECS = 14400
HARD_MAX_TUNNEL_TTL_SECS = 86400
MIN_TUNNEL_TTL_SECS = 60


def parse_duration_secs(value: Any) -> int:
    """Parse a positive duration (seconds int/float or string like '30m', '1h30m', '4h').

    Raises `ValueError` on invalid, boolean, non-finite, or non-positive values.
    """
    if isinstance(value, bool) or value is None:
        raise ValueError(f'invalid duration: {value!r}')
    if isinstance(value, (int, float)):
        fval = float(value)
        if not math.isfinite(fval) or fval <= 0:
            raise ValueError(f'duration must be positive: {value!r}')
        return int(round(fval))
    if not isinstance(value, str):
        raise ValueError(f'invalid duration: {value!r}')
    s = value.strip()
    if not s:
        raise ValueError('duration must not be empty')
    if s.isdigit():
        secs = int(s)
        if secs <= 0:
            raise ValueError(f'duration must be positive: {value!r}')
        return secs
    if _DURATION_FULL_RE.fullmatch(s) is None:
        raise ValueError(f'invalid duration {value!r} (expected e.g. 30m, 1h, 1h30m, 3600)')
    total = 0
    seen_units: set[str] = set()
    for num_s, unit_s in _DURATION_TOKEN_RE.findall(s):
        u = unit_s.lower()
        if u in seen_units:
            raise ValueError(f'duplicate unit in duration {value!r}')
        seen_units.add(u)
        total += int(num_s) * _DURATION_UNITS_SECS[u]
    if total <= 0:
        raise ValueError(f'duration must be positive: {value!r}')
    return total


def _parse_port_set(raw: Any) -> frozenset[int]:
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return frozenset()
    out: set[int] = set()
    for item in raw:
        if isinstance(item, bool):
            continue
        if isinstance(item, int):
            p = item
        elif isinstance(item, str) and item.strip().isdigit():
            p = int(item.strip())
        else:
            continue
        if 1 <= p <= 65535:
            out.add(p)
    return frozenset(out)


def _clamp_int(raw: Any, default: int, lo: int, hi: int) -> int:
    if isinstance(raw, bool) or raw is None:
        return default
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, val))


def get_tunnels_config(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return normalized `[tunnels]` policy configuration."""
    root = load_config() if cfg is None else cfg
    raw = root.get('tunnels') if isinstance(root, dict) else None
    tcfg = raw if isinstance(raw, dict) else {}

    try:
        max_ttl = parse_duration_secs(tcfg.get('max_ttl', DEFAULT_TUNNEL_MAX_TTL_SECS))
    except ValueError:
        max_ttl = DEFAULT_TUNNEL_MAX_TTL_SECS
    max_ttl = max(MIN_TUNNEL_TTL_SECS, min(HARD_MAX_TUNNEL_TTL_SECS, max_ttl))

    try:
        default_ttl = parse_duration_secs(tcfg.get('default_ttl', DEFAULT_TUNNEL_TTL_SECS))
    except ValueError:
        default_ttl = DEFAULT_TUNNEL_TTL_SECS
    default_ttl = max(MIN_TUNNEL_TTL_SECS, min(max_ttl, default_ttl))

    return {
        'enabled': bool(tcfg.get('enabled', False)),
        'allow_hosts': _normalize_ctl_target_list(tcfg.get('allow_hosts')),
        'allow_local_forward': bool(tcfg.get('allow_local_forward', True)),
        'allow_remote_forward': bool(tcfg.get('allow_remote_forward', False)),
        'allowed_local_ports': _parse_port_set(tcfg.get('allowed_local_ports')),
        'blocked_local_ports': _parse_port_set(tcfg.get('blocked_local_ports')),
        'min_port': _clamp_int(tcfg.get('min_port', 1024), 1024, 1, 65535),
        'default_ttl_secs': default_ttl,
        'max_ttl_secs': max_ttl,
        'max_per_host': _clamp_int(tcfg.get('max_per_host', 8), 8, 1, 64),
        'max_total': _clamp_int(tcfg.get('max_total', 16), 16, 1, 128),
        'notify': bool(tcfg.get('notify', True)),
    }


def is_tunnel_host_allowed(host: str, tcfg: dict[str, Any] | None = None) -> bool:
    """Return True if remote caller `host` is permitted to open ephemeral tunnels."""
    h = (host or '').strip()
    if not h or h.lower() == 'local':
        return True
    eff = get_tunnels_config() if tcfg is None else tcfg
    if not eff.get('enabled'):
        return False
    patterns = eff.get('allow_hosts') or []
    if not patterns:
        return False
    return _ctl_target_matches_patterns(h, list(patterns))
