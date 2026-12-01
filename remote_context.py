"""Single source of truth for parsing `ssh.py` / `reattach.py` / `ssh` cmdlines and resolving remote context.

Replaces the duplicated hand-rolled parsers in `state.py` and `telemetry.py` and
derives `ssh.py` option handling directly from its argparse flag definitions.
"""

from __future__ import annotations

import os
from typing import Any, Sequence

from . import ssh_util

# Options that take a following value argument in OpenSSH `ssh` CLI
_SSH_VALUE_OPTS = frozenset('BbcDEeFIiJLlmOopQRSWw')

# Options accepted by `kitty_mux/ssh.py` (kept in lockstep with `ssh.py:build_arg_parser`)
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


def parse_ssh_py_argv(args: Sequence[str]) -> dict[str, Any]:
    """Parse arguments following `ssh.py` into `{'host', 'session', 'ws_id', 'dir', 'auto', ...}`."""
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


def parse_direct_ssh_argv(args: Sequence[str]) -> str | None:
    """Extract destination host from arguments following `ssh`."""
    i = 0
    n = len(args)
    host: str | None = None
    while i < n:
        tok = str(args[i])
        if tok == '--':
            if i + 1 < n:
                host = str(args[i + 1])
            break
        if tok.startswith('-') and len(tok) > 1:
            if len(tok) == 2 and tok[1] in _SSH_VALUE_OPTS:
                i += 2
                continue
            i += 1
            continue
        host = tok
        break
    if not host:
        return None
    if '@' in host:
        host = host.split('@', 1)[1]
    if not ssh_util.is_valid_host(host):
        return None
    return host


def extract_host_from_cmdline(cmdline: Sequence[str]) -> tuple[str | None, str | None]:
    """Extract `(host, session)` from a process cmdline (`ssh.py`, `reattach.py`, or `ssh`)."""
    ident = extract_identity_from_cmdline(cmdline)
    if not ident:
        return (None, None)
    return (ident.get('host') or None, ident.get('session') or None)


def extract_identity_from_cmdline(cmdline: Sequence[str]) -> dict[str, Any] | None:
    """Parse a Kitty window's immutable launch cmdline into a trusted pane identity dict."""
    if not cmdline:
        return None
    tokens = [str(t) for t in cmdline]

    # 1. kitty_mux/ssh.py (or legacy kitty_shpool/ssh.py, shpool_ssh.py)
    for idx, arg in enumerate(tokens):
        base = os.path.basename(arg)
        if base in ('ssh.py', 'shpool_ssh.py') and (
            base == 'shpool_ssh.py' or 'kitty_mux' in arg or 'kitty_shpool' in arg
        ):
            parsed = parse_ssh_py_argv(tokens[idx + 1:])
            if parsed.get('host'):
                return {
                    'host': parsed['host'],
                    'session': parsed.get('session') or '',
                    'ws_id': parsed.get('ws_id') or '',
                    'ws_name': '',
                    'is_placeholder': False,
                }
            return None

    # 2. kitty_mux/reattach.py
    for idx, arg in enumerate(tokens):
        base = os.path.basename(arg)
        if base == 'reattach.py' and ('kitty_mux' in arg or 'kitty_shpool' in arg):
            return parse_reattach_argv(tokens[idx + 1:])

    # 3. Direct `ssh` or `kitten ssh`
    for idx, arg in enumerate(tokens):
        if os.path.basename(arg) == 'ssh':
            host = parse_direct_ssh_argv(tokens[idx + 1:])
            if host:
                return {
                    'host': host,
                    'session': '',
                    'ws_id': '',
                    'ws_name': '',
                    'is_placeholder': False,
                }
            break

    return None


def extract_cmdline_identity(window: Any) -> dict[str, Any] | None:
    """Inspect a Kitty window's launch cmdline (NOT user_vars) for trusted identity."""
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


def _extract_foreground_ssh_host(window: Any) -> str | None:
    """Check if the window is currently running an interactive `ssh <host>` foreground command."""
    child = getattr(window, 'child', None)
    if child is None:
        return None
    fg_procs = getattr(child, 'foreground_processes', None)
    if fg_procs:
        for proc in fg_procs:
            cl = proc.get('cmdline') if isinstance(proc, dict) else getattr(proc, 'cmdline', None)
            if cl:
                h, _s = extract_host_from_cmdline(list(cl))
                if h:
                    return h
    fg_cl = getattr(child, 'foreground_cmdline', None)
    if fg_cl:
        h, _s = extract_host_from_cmdline(list(fg_cl))
        if h:
            return h
    return None


def _sanitize_cwd(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or len(s) > 4096:
        return None
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in s):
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
        host = _extract_foreground_ssh_host(window)

    uv = getattr(window, 'user_vars', None) or {}
    cwd = _sanitize_cwd(uv.get('remote_cwd'))
    if host and not cwd:
        reported = getattr(window, 'last_reported_cwd', None)
        if not reported:
            child = getattr(window, 'child', None)
            if child is not None:
                reported = getattr(child, 'last_reported_cwd', None)
        if isinstance(reported, str) and reported.startswith('/'):
            cwd = _sanitize_cwd(reported)

    ws_meta = registry.get_workspace_for_window(window)
    if ws_meta and ssh_util.is_local_host(ws_meta.get('host')):
        host = ssh_util.LOCAL_HOST_ALIAS

    return {'host': host, 'session': session, 'cwd': cwd}
