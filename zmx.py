"""Shared zmx binary discovery, environment, list parsing, and PTY naming helpers."""

from __future__ import annotations

from contextlib import suppress
import os
import re
import shutil
import sys
from typing import Any

# Valid zmx session name and workspace id: starts with alnum, no whitespace/control chars/leading '-'
SESSION_NAME_RE = re.compile(r'\A[A-Za-z0-9][A-Za-z0-9_.@:-]{0,127}\Z')
WS_ID_RE = re.compile(r'\A[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z')
PTY_NAME_RE = re.compile(r'\Akmux_([A-Za-z0-9_-]+)_p(\d+)\Z')

# Canonical POSIX shell snippet to find `zmx` on a remote host (including cargo bin).
REMOTE_ZMX_FIND_SH = (
    'export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"; '
    'ZMX=""; '
    'for b in "$(command -v zmx 2>/dev/null)" "$HOME/.local/bin/zmx" '
    '"$HOME/.cargo/bin/zmx" /opt/homebrew/bin/zmx /usr/local/bin/zmx /usr/bin/zmx; do '
    '[ -n "$b" ] && [ -x "$b" ] && { ZMX="$b"; break; }; done'
)


def validate_session_name(name: str | None) -> str:
    """Validate and return a zmx session name, or raise `ValueError` (rejects leading/trailing whitespace & control chars, E-9)."""
    if not isinstance(name, str):
        raise ValueError('session name must be a string')
    if not name or not SESSION_NAME_RE.match(name):
        raise ValueError(f'invalid zmx session name: {name!r}')
    return name


def is_valid_session_name(name: str | None) -> bool:
    try:
        validate_session_name(name)
        return True
    except ValueError:
        return False


def is_valid_ws_id(ws_id: str | None) -> bool:
    if not isinstance(ws_id, str):
        return False
    return bool(WS_ID_RE.match(ws_id))


def find_local_zmx() -> str | None:
    """Locate a local `zmx` executable if installed."""
    found = shutil.which('zmx')
    if found and os.access(found, os.X_OK):
        return found
    for cand in (
        os.path.expanduser('~/.local/bin/zmx'),
        os.path.expanduser('~/.cargo/bin/zmx'),
        '/opt/homebrew/bin/zmx',
        '/usr/local/bin/zmx',
        '/usr/bin/zmx',
    ):
        if os.path.exists(cand) and os.access(cand, os.X_OK):
            return cand
    return None


# Canonical POSIX shell snippet to populate login/user PATH before running
# `exec_cmd` or `resurrect_cmd` inside `/bin/sh -c` (GUI macOS LaunchServices
# inherits a stripped `/usr/bin:/bin:/usr/sbin:/sbin` PATH, and non-login SSH
# commands lack `~/.local/bin`, Homebrew, nvm, etc.). Preserves strict POSIX
# `/bin/sh` quoting safety for `eval "$1"` (never delegates `eval` to fish).
POSIX_PATH_BOOTSTRAP_SH = (
    'if [ -x /usr/libexec/path_helper ]; then eval "$(/usr/libexec/path_helper -s)" 2>/dev/null || true; fi; '
    'for _d in /usr/local/sbin /usr/local/bin /opt/homebrew/sbin /opt/homebrew/bin '
    '"$HOME/.cargo/bin" "$HOME/bin" "$HOME/.local/bin"; do '
    '[ -d "$_d" ] && case ":$PATH:" in *":$_d:"*) ;; *) PATH="$_d:$PATH" ;; esac; '
    'done; export PATH; '
    '_cmd=""; _rest="$1"; _need_path=0; '
    'while [ -n "$_rest" ]; do '
    '_tok="${_rest%% *}"; '
    'if [ "$_tok" = "$_rest" ]; then _rest=""; else _rest="${_rest#* }"; fi; '
    'case "$_tok" in '
    '"") ;; '
    r'''*=*\'*|*=*\"*|*=*\\*) _need_path=1; _cmd=""; break ;; '''
    '*=*) ;; '
    'exec|env) _cmd=""; break ;; '
    '*) _cmd="$_tok"; break ;; '
    'esac; done; '
    'if [ "$_need_path" -eq 1 ] || { [ -n "$_cmd" ] && ! command -v "$_cmd" >/dev/null 2>&1; }; then '
    '_sh="${SHELL:-/bin/sh}"; _shb="${_sh##*/}"; _lp=""; '
    'if [ "$_shb" = "fish" ]; then '
    '_lp="$("$_sh" -lc \'printf "\\n__KMUX_PATH__%s\\n" (string join : $PATH)\' </dev/null 2>/dev/null '
    '| sed -n \'s/^__KMUX_PATH__//p\' | tail -n 1)"; '
    'else '
    '_lp="$("$_sh" -lic \'printf "\\n__KMUX_PATH__%s\\n" "$PATH"\' </dev/null 2>/dev/null '
    '| sed -n \'s/^__KMUX_PATH__//p\' | tail -n 1)"; '
    '[ -n "$_lp" ] || _lp="$("$_sh" -lc \'printf "\\n__KMUX_PATH__%s\\n" "$PATH"\' </dev/null 2>/dev/null '
    '| sed -n \'s/^__KMUX_PATH__//p\' | tail -n 1)"; '
    'fi; '
    '[ -n "$_lp" ] && PATH="$_lp:$PATH" && export PATH; '
    'fi; unset _d _cmd _rest _tok _need_path _sh _shb _lp'
)


def build_posix_wrapper_cmd(*, for_resurrect: bool = False) -> str:
    """Build the `/bin/sh -c` script body for `exec_cmd` or `resurrect_cmd`."""
    if for_resurrect:
        return f'{POSIX_PATH_BOOTSTRAP_SH}; eval "$1"; exec "${{SHELL:-/bin/sh}}" -l'
    return f'{POSIX_PATH_BOOTSTRAP_SH}; eval "$1"'


def local_zmx_env() -> dict[str, str]:
    """Environment dict for local `zmx` calls (enriches minimal GUI PATH & Linux XDG_RUNTIME_DIR)."""
    env = dict(os.environ)
    env['ZMX_NO_DETACH_KEY'] = '1'
    cur_path = env.get('PATH') or ''
    parts = [p for p in cur_path.split(os.pathsep) if p]
    seen = set(parts)
    # Preserve existing PATH priority while ensuring standard user/brew/local dirs exist
    # when launched from macOS LaunchServices (PATH=/usr/bin:/bin:/usr/sbin:/sbin).
    extra_dirs = [
        os.path.expanduser('~/.local/bin'),
        os.path.expanduser('~/bin'),
        os.path.expanduser('~/.cargo/bin'),
        '/opt/homebrew/bin',
        '/opt/homebrew/sbin',
        '/usr/local/bin',
        '/usr/local/sbin',
    ]
    missing = [d for d in extra_dirs if d not in seen and os.path.isdir(d)]
    if missing:
        parts.extend(missing)
        env['PATH'] = os.pathsep.join(parts)
    if sys.platform.startswith('linux'):
        env.setdefault('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')
    return env


def make_pty_name(ws_id: str, seq: int) -> str:
    """Build the canonical zmx PTY session name for a workspace pane."""
    return f'kmux_{ws_id}_p{int(seq)}'


def parse_pty_name(name: str | None) -> tuple[str, int] | None:
    """Parse `kmux_<ws_id>_p<seq>` into `(ws_id, seq)`, or None if not matching."""
    if not isinstance(name, str):
        return None
    m = PTY_NAME_RE.match(name.strip())
    if not m:
        return None
    return (m.group(1), int(m.group(2)))


def parse_zmx_list_detailed(stdout: str) -> dict[str, dict[str, Any]]:
    """Parse `zmx list` output into `{name: {'status', 'clients', 'pid', 'kv'}}`."""
    out: dict[str, dict[str, Any]] = {}
    for line in (stdout or '').splitlines():
        s = line.strip()
        if not s or s.startswith('no sessions found'):
            continue
        kv: dict[str, str] = {}
        for tok in s.split():
            if '=' in tok:
                k, v = tok.split('=', 1)
                kv[k] = v
        name = kv.get('name', '').strip()
        if not name:
            # Support `zmx list --short` (one session name per line)
            if '=' not in s and len(s.split()) == 1:
                name = s
            else:
                continue
        clients = 0
        with suppress(ValueError):
            clients = int(kv.get('clients', '0'))
        pid: int | None = None
        if 'pid' in kv:
            with suppress(ValueError):
                pid = int(kv['pid'])
        out[name] = {
            'status': 'attached' if clients > 0 else 'detached',
            'clients': clients,
            'pid': pid,
            'kv': kv,
        }
    return out


def parse_zmx_list(stdout: str) -> list[tuple[str, str]]:
    """Parse `zmx list` output into `[(name, 'attached'|'detached'), ...]`."""
    detailed = parse_zmx_list_detailed(stdout)
    return [(name, info['status']) for name, info in detailed.items()]
