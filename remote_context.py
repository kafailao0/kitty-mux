"""Single source of truth for parsing `ssh.py` / `reattach.py` / `ssh` cmdlines and resolving remote context.

Replaces the duplicated hand-rolled parsers in `state.py` and `telemetry.py`:
  - Matches our own `ssh.py` / `reattach.py` scripts by resolved realpath (works
    even for symlinked checkouts in arbitrary directories).
  - Parses direct `ssh` ONLY when `argv[0]` is `ssh` or `kitten`/`kitty` with
    an `ssh` subcommand (never misidentifying `rsync -e ssh ...` or `man ssh`).
  - Handles bundled short SSH flags like `-vp 22 devbox` and `--kitten` args.
"""

from __future__ import annotations

import os
from typing import Any, Sequence

from . import ssh_util

_PKG_DIR = os.path.dirname(os.path.realpath(__file__))
_SSH_SCRIPT_REALPATH = os.path.realpath(os.path.join(_PKG_DIR, 'ssh.py'))
_REATTACH_SCRIPT_REALPATH = os.path.realpath(os.path.join(_PKG_DIR, 'reattach.py'))

# Options that take a following value argument in OpenSSH `ssh` CLI
_SSH_VALUE_OPTS = frozenset('BbcDEeFIiJLlmOopQRSWw')

# Options accepted by `kitty_mux/ssh.py` (kept in lockstep with `ssh.py` argparse)
SSH_PY_VALUE_OPTS = frozenset((
    '-s', '--session',
    '-d', '--dir',
    '--connect-timeout',
    '--ws-id',
    '--client-id',
    '--resurrect-cmd',
    '--prefill-cmd',
))
SSH_PY_FLAG_OPTS = frozenset((
    '--auto',
    '-1', '--once',
))


def _is_our_ssh_script(arg: str) -> bool:
    base = os.path.basename(arg)
    if base == 'shpool_ssh.py':
        return True
    if base != 'ssh.py':
        return False
    if 'kitty_mux' in arg or 'kitty_shpool' in arg:
        return True
    try:
        return os.path.realpath(arg) == _SSH_SCRIPT_REALPATH
    except OSError:
        return False


def _is_our_reattach_script(arg: str) -> bool:
    if os.path.basename(arg) != 'reattach.py':
        return False
    if 'kitty_mux' in arg or 'kitty_shpool' in arg:
        return True
    try:
        return os.path.realpath(arg) == _REATTACH_SCRIPT_REALPATH
    except OSError:
        return False


def parse_ssh_py_argv(args: Sequence[str]) -> dict[str, Any]:
    """Parse arguments following `ssh.py` into `{'host', 'session', 'ws_id', 'dir', 'auto'}`."""
    host: str | None = None
    session: str | None = None
    ws_id: str | None = None
    remote_dir: str | None = None
    auto = False

    i = 0
    n = len(args)
    while i < n:
        tok = str(args[i])
        if tok == '--':
            if i + 1 < n and host is None:
                host = str(args[i + 1])
            break
        if tok in SSH_PY_VALUE_OPTS:
            val = str(args[i + 1]) if i + 1 < n else ''
            if tok in ('-s', '--session'):
                session = val
            elif tok == '--ws-id':
                ws_id = val
            elif tok in ('-d', '--dir'):
                remote_dir = val
            i += 2
            continue
        if tok in SSH_PY_FLAG_OPTS:
            if tok == '--auto':
                auto = True
            i += 1
            continue
        if tok.startswith('--') and '=' in tok:
            opt, val = tok.split('=', 1)
            if opt == '--session':
                session = val
            elif opt == '--ws-id':
                ws_id = val
            elif opt == '--dir':
                remote_dir = val
            i += 1
            continue
        if tok.startswith('-'):
            i += 1
            continue
        if host is None:
            host = tok
        i += 1

    if host and not ssh_util.is_local_host(host) and not ssh_util.is_valid_host(host):
        host = None
    if host and not session and not auto:
        session = 'main'
    return {
        'host': host,
        'session': session,
        'ws_id': ws_id,
        'dir': remote_dir,
        'auto': auto,
    }


def parse_reattach_argv(args: Sequence[str]) -> dict[str, Any] | None:
    """Parse positional arguments following `reattach.py` (`host ws_id ws_name owner os_wid`)."""
    if len(args) < 2:
        return None
    host = str(args[0]).strip()
    ws_id = str(args[1]).strip()
    ws_name = str(args[2]).strip() if len(args) > 2 else ws_id
    if not host or not ws_id:
        return None
    if not ssh_util.is_local_host(host) and not ssh_util.is_valid_host(host):
        return None
    return {
        'host': host,
        'session': '',
        'ws_id': ws_id,
        'ws_name': ws_name,
        'is_placeholder': True,
    }


def parse_direct_ssh_argv(args: Sequence[str], *, allow_kitten_opts: bool = False) -> tuple[str | None, str | None]:
    """Extract `(host, session)` from arguments following `ssh` or `kitten ssh`."""
    i = 0
    n = len(args)
    host: str | None = None
    session: str | None = None
    while i < n:
        tok = str(args[i])
        if tok == '--':
            if i + 1 < n:
                host = str(args[i + 1])
            break
        if allow_kitten_opts:
            if tok == '--kitten' and i + 1 < n:
                kv = str(args[i + 1])
                if kv.startswith('env=SHPOOL_SESSION='):
                    session = kv.split('=', 2)[2]
                i += 2
                continue
            if tok.startswith('--kitten='):
                kv = tok.split('=', 1)[1]
                if kv.startswith('env=SHPOOL_SESSION='):
                    session = kv.split('=', 2)[2]
                i += 1
                continue
        if tok.startswith('--') and len(tok) > 2:
            i += 1
            continue
        if tok.startswith('-') and len(tok) > 1:
            # Handle bundled short flags like `-vp 22` or `-p22` or `-oBatchMode=yes`
            consumed_next = False
            for j, ch in enumerate(tok[1:]):
                if ch in _SSH_VALUE_OPTS:
                    if j == len(tok) - 2:
                        consumed_next = True
                    # Either way, remaining characters (if any) belong to this option's value
                    break
            i += 2 if consumed_next else 1
            continue
        host = tok
        break

    if not host:
        return (None, None)
    if '@' in host:
        host = host.split('@', 1)[1]
    if not ssh_util.is_valid_host(host):
        return (None, None)
    return (host, session)


def _parse_kmux_cli_argv(args: Sequence[str]) -> tuple[str | None, str | None]:
    reserved = {'ls', 'list', 'kill', 'rm', 'detach', 'status', 'reset', 'install-ctl', 'prune', 'rename', 'mv'}
    pos: list[str] = []
    i = 0
    n = len(args)
    while i < n:
        tok = str(args[i])
        if tok in ('-d', '--dir') and i + 1 < n:
            i += 2
            continue
        if tok.startswith('--dir=') or tok.startswith('-'):
            i += 1
            continue
        pos.append(tok)
        i += 1
    if len(pos) < 2 or pos[0] in reserved:
        return (None, None)
    host = pos[0].split('@', 1)[-1]
    if not ssh_util.is_local_host(host) and not ssh_util.is_valid_host(host):
        return (None, None)
    sub = pos[1]
    if sub in reserved:
        return (None, None)
    if sub in ('attach', 'a'):
        return (host, pos[2]) if len(pos) >= 3 else (None, None)
    if sub == 'new':
        return (host, pos[2] if len(pos) >= 3 else None)
    return (host, sub)


def extract_identity_from_cmdline(cmdline: Sequence[str]) -> dict[str, Any] | None:
    """Parse a Kitty window's launch cmdline into a trusted pane identity dict."""
    if not cmdline:
        return None
    tokens = [str(t) for t in cmdline]
    base0 = os.path.basename(tokens[0]) if tokens else ''

    # 1. kitty_mux/ssh.py (direct or invoked via python3)
    if _is_our_ssh_script(tokens[0]):
        parsed = parse_ssh_py_argv(tokens[1:])
        if parsed.get('host'):
            return {
                'host': parsed['host'],
                'session': parsed.get('session') or '',
                'ws_id': parsed.get('ws_id') or '',
                'ws_name': '',
                'is_placeholder': False,
            }
        return None
    if base0.startswith('python') and len(tokens) >= 2:
        # Handle `python3 [-u|-B|...] /path/to/ssh.py ...`
        script_idx = 1
        while script_idx < len(tokens) and tokens[script_idx].startswith('-'):
            script_idx += 1
        if script_idx < len(tokens):
            if _is_our_ssh_script(tokens[script_idx]):
                parsed = parse_ssh_py_argv(tokens[script_idx + 1:])
                if parsed.get('host'):
                    return {
                        'host': parsed['host'],
                        'session': parsed.get('session') or '',
                        'ws_id': parsed.get('ws_id') or '',
                        'ws_name': '',
                        'is_placeholder': False,
                    }
                return None
            if _is_our_reattach_script(tokens[script_idx]):
                return parse_reattach_argv(tokens[script_idx + 1:])

    # 2. Direct reattach.py
    if _is_our_reattach_script(tokens[0]):
        return parse_reattach_argv(tokens[1:])

    # 3. Direct `ssh` or `kitten ssh` / `kitty +kitten ssh` ONLY (never `rsync -e ssh` or `man ssh`)
    if base0 == 'ssh':
        host, sess = parse_direct_ssh_argv(tokens[1:], allow_kitten_opts=False)
        if host:
            return {
                'host': host,
                'session': sess or '',
                'ws_id': '',
                'ws_name': '',
                'is_placeholder': False,
            }
        return None

    if base0 in ('kitten', 'kitty') and len(tokens) >= 2:
        # e.g. `kitten ssh ...` or `kitty +kitten ssh ...`
        ssh_pos = -1
        if tokens[1] == 'ssh':
            ssh_pos = 1
        elif tokens[1] == '+kitten' and len(tokens) >= 3 and tokens[2] == 'ssh':
            ssh_pos = 2
        if ssh_pos >= 0:
            host, sess = parse_direct_ssh_argv(tokens[ssh_pos + 1:], allow_kitten_opts=True)
            if host:
                return {
                    'host': host,
                    'session': sess or '',
                    'ws_id': '',
                    'ws_name': '',
                    'is_placeholder': False,
                }
            return None

    # 4. `kmux` / `sp` CLI subcommand
    if base0 in ('kmux', 'sp'):
        host, sess = _parse_kmux_cli_argv(tokens[1:])
        if host:
            return {
                'host': host,
                'session': sess or '',
                'ws_id': '',
                'ws_name': '',
                'is_placeholder': False,
            }

    return None


def extract_host_from_cmdline(cmdline: Sequence[str]) -> tuple[str | None, str | None]:
    """Extract `(host, session)` from a process cmdline (`ssh.py`, `reattach.py`, `ssh`, `kmux`)."""
    ident = extract_identity_from_cmdline(cmdline)
    if not ident:
        return (None, None)
    return (ident.get('host') or None, ident.get('session') or None)


def extract_cmdline_identity(window: Any) -> dict[str, Any] | None:
    """Inspect a Kitty window's immutable launch cmdline (NOT user_vars) for trusted identity."""
    if window is None:
        return None
    child = getattr(window, 'child', None)
    if child is not None:
        cl = getattr(child, 'cmdline', None)
        if cl:
            ident = extract_identity_from_cmdline(list(cl))
            if ident:
                return ident
    cl = getattr(window, 'cmdline', None)
    if cl:
        ident = extract_identity_from_cmdline(list(cl))
        if ident:
            return ident
    return None


def _extract_foreground_ssh_context(window: Any) -> tuple[str | None, str | None]:
    """Check if the window is currently running an interactive `ssh`/`ssh.py`/`kmux` foreground command."""
    child = getattr(window, 'child', None)
    if child is None:
        return (None, None)
    fg_procs = getattr(child, 'foreground_processes', None)
    if fg_procs:
        for proc in fg_procs:
            cl = proc.get('cmdline') if isinstance(proc, dict) else getattr(proc, 'cmdline', None)
            if cl:
                h, s = extract_host_from_cmdline(list(cl))
                if h:
                    return (h, s)
    fg_cl = getattr(child, 'foreground_cmdline', None)
    if fg_cl:
        h, s = extract_host_from_cmdline(list(fg_cl))
        if h:
            return (h, s)
    return (None, None)


def sanitize_cwd(raw: Any) -> str | None:
    """Validate an OSC/reported CWD: must be an absolute `/` or `~` path with no control chars."""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or len(s) > 4096:
        return None
    if not (s.startswith('/') or s.startswith('~')):
        return None
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F or ch in ('\u2028', '\u2029') for ch in s):
        return None
    return s


def detect_remote_context(window: Any) -> dict[str, str | None]:
    """Return `{'host': str|None, 'session': str|None, 'cwd': str|None}` for a Kitty window.

    Identity (`host`, `session`) is resolved ONLY from the trusted Kitty-side pane
    registry and process cmdlines — NEVER from untrusted OSC-writable user vars.
    """
    if window is None:
        return {'host': None, 'session': None, 'cwd': None}

    from . import registry

    ident = registry.resolve_pane_identity(window)
    host: str | None = (ident.get('host') or None) if ident else None
    session: str | None = (ident.get('session') or None) if ident else None

    if not host:
        fg_host, fg_sess = _extract_foreground_ssh_context(window)
        if fg_host:
            host = fg_host
            if not session and fg_sess:
                session = fg_sess

    uv = getattr(window, 'user_vars', None) or {}
    cwd = sanitize_cwd(uv.get('remote_cwd'))
    if host and not cwd:
        reported = getattr(window, 'last_reported_cwd', None)
        if not reported:
            child = getattr(window, 'child', None)
            if child is not None:
                reported = getattr(child, 'last_reported_cwd', None)
        if isinstance(reported, str) and reported.startswith('/'):
            cwd = sanitize_cwd(reported)

    ws_meta = registry.get_workspace_for_window(window)
    if ws_meta and ssh_util.is_local_host(ws_meta.get('host')):
        host = ssh_util.LOCAL_HOST_ALIAS

    return {'host': host, 'session': session, 'cwd': cwd}
