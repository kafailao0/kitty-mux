"""Single source of truth for parsing `ssh.py` / `reattach.py` / `ssh` cmdlines and resolving remote context.

Identity model (C-1):
  - A Kitty window's OWN identity is derived strictly from `window.child.argv`
    (Kitty's immutable launch argv, available immediately before exec and never
    rewritten when macOS `/usr/bin/python3` re-execs `Python.framework/.../Python`).
  - Live `child.cmdline` / `child.foreground_processes` is used ONLY for
    foreground interactive `ssh` detection.
  - Script matching compares resolved realpaths against our own `ssh.py` /
    `reattach.py` (handling arbitrary Python interpreter paths and symlinked checkouts).
  - Direct `ssh` matching checks ONLY `argv[0] == 'ssh'` or `kitten`/`kitty`
    `ssh` subcommands (never misidentifying `rsync -e ssh ...` or `man ssh`).
"""

from __future__ import annotations

import os
from typing import Any, Sequence
from urllib.parse import unquote, urlsplit

from . import ssh_util
from . import zmx

_PKG_DIR = os.path.dirname(os.path.realpath(__file__))
_SSH_SCRIPT_REALPATH = os.path.realpath(os.path.join(_PKG_DIR, 'ssh.py'))
_MUX_ATTACH_SCRIPT_REALPATH = os.path.realpath(os.path.join(_PKG_DIR, 'mux_attach.py'))
_REATTACH_SCRIPT_REALPATH = os.path.realpath(os.path.join(_PKG_DIR, 'reattach.py'))

# Options that take a following value argument in OpenSSH `ssh` CLI
_SSH_VALUE_OPTS = frozenset('BbcDEeFIiJLlmOopQRSWw')

# Options accepted by `kitty_mux/ssh.py`
SSH_PY_VALUE_OPTS = frozenset((
    '-s', '--session',
    '-d', '--dir',
    '--connect-timeout',
    '--ws-id',
    '--client-id',
    '--resurrect-cmd',
    '--prefill-cmd',
    '--exec-cmd',
))
SSH_PY_FLAG_OPTS = frozenset((
    '--auto',
    '-1', '--once',
    '--no-auto-wake',
))

# Python interpreter options that consume a following argument (e.g. `-W ignore`, `-X utf8`)
_PY_VALUE_OPTS = frozenset(('-W', '-X', '--check-hash-based-pycs'))


def _is_python_executable(arg0: str) -> bool:
    base = os.path.basename(arg0).lower()
    return base.startswith('python')


def _is_our_ssh_script(arg: str) -> bool:
    base = os.path.basename(arg)
    if base not in ('ssh.py', 'mux_attach.py'):
        return False
    try:
        rp = os.path.realpath(arg)
        return rp in (_SSH_SCRIPT_REALPATH, _MUX_ATTACH_SCRIPT_REALPATH)
    except OSError:
        return False


def _is_our_reattach_script(arg: str) -> bool:
    if os.path.basename(arg) != 'reattach.py':
        return False
    try:
        return os.path.realpath(arg) == _REATTACH_SCRIPT_REALPATH
    except OSError:
        return False


def _find_python_script_index(tokens: Sequence[str]) -> int | None:
    """Return index of the script argument after a Python interpreter and its flags, or None."""
    if len(tokens) < 2 or not _is_python_executable(tokens[0]):
        return None
    i = 1
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == '--':
            return (i + 1) if (i + 1) < n else None
        if tok in ('-c', '-m'):
            return None
        if tok in _PY_VALUE_OPTS:
            i += 2
            continue
        if tok.startswith('-'):
            i += 1
            continue
        return i
    return None


def parse_ssh_py_argv(args: Sequence[str]) -> dict[str, Any]:
    """Parse arguments following `ssh.py` into `{'host', 'session', 'ws_id', 'dir', 'auto', 'exec_cmd'}`."""
    host: str | None = None
    session: str | None = None
    ws_id: str | None = None
    remote_dir: str | None = None
    exec_cmd: str | None = None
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
            elif tok == '--exec-cmd':
                exec_cmd = val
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
            elif opt == '--exec-cmd':
                exec_cmd = val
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
    if session is not None and not zmx.is_valid_session_name(session):
        session = None
    if ws_id is not None and not zmx.is_valid_ws_id(ws_id):
        ws_id = None
    if host and not session and not auto:
        session = 'main'
    return {
        'host': host,
        'session': session,
        'ws_id': ws_id,
        'dir': remote_dir,
        'auto': auto,
        'exec_cmd': exec_cmd,
    }


def parse_reattach_argv(args: Sequence[str]) -> dict[str, Any] | None:
    """Parse arguments following `reattach.py` (named `--host=`/`--ws-id=`/... or legacy positionals)."""
    host = ''
    ws_id = ''
    ws_name = ''
    pos: list[str] = []
    i = 0
    n = len(args)
    while i < n:
        tok = str(args[i])
        if tok.startswith('--host='):
            host = tok.split('=', 1)[1].strip()
        elif tok.startswith('--ws-id='):
            ws_id = tok.split('=', 1)[1].strip()
        elif tok.startswith('--ws-name='):
            ws_name = tok.split('=', 1)[1].strip()
        elif tok.startswith(('--owner=', '--os-wid=')):
            pass
        elif tok in ('--host', '--ws-id', '--ws-name', '--owner', '--os-wid') and i + 1 < n:
            val = str(args[i + 1]).strip()
            if tok == '--host':
                host = val
            elif tok == '--ws-id':
                ws_id = val
            elif tok == '--ws-name':
                ws_name = val
            i += 2
            continue
        elif tok == '--':
            pos.extend(str(x).strip() for x in args[i + 1:])
            break
        elif not tok.startswith('-'):
            pos.append(tok.strip())
        i += 1

    if not host and len(pos) >= 1:
        host = pos[0]
    if not ws_id and len(pos) >= 2:
        ws_id = pos[1]
    if not ws_name and len(pos) >= 3:
        ws_name = pos[2]
    if not host or not ws_id:
        return None
    if not zmx.is_valid_ws_id(ws_id):
        return None
    if not ssh_util.is_local_host(host) and not ssh_util.is_valid_host(host):
        return None
    return {
        'host': host,
        'session': '',
        'ws_id': ws_id,
        'ws_name': ws_name or ws_id,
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
            consumed_next = False
            for j, ch in enumerate(tok[1:]):
                if ch in _SSH_VALUE_OPTS:
                    if j == len(tok) - 2:
                        consumed_next = True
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
    """Parse a Kitty window's launch argv into a trusted pane identity dict."""
    if not cmdline:
        return None
    tokens = [str(t) for t in cmdline]
    base0 = os.path.basename(tokens[0]) if tokens else ''

    # 1. Direct script execution (`ssh.py` or `reattach.py`)
    if _is_our_ssh_script(tokens[0]):
        parsed = parse_ssh_py_argv(tokens[1:])
        if parsed.get('host'):
            return {
                'host': parsed['host'],
                'session': parsed.get('session') or '',
                'ws_id': parsed.get('ws_id') or '',
                'ws_name': '',
                'is_placeholder': False,
                'exec_cmd': parsed.get('exec_cmd') or '',
            }
        return None
    if _is_our_reattach_script(tokens[0]):
        return parse_reattach_argv(tokens[1:])

    # 2. Interpreter-launched script (handles python3, macOS Python.framework/.../Python, flags)
    script_idx = _find_python_script_index(tokens)
    if script_idx is not None:
        if _is_our_ssh_script(tokens[script_idx]):
            parsed = parse_ssh_py_argv(tokens[script_idx + 1:])
            if parsed.get('host'):
                return {
                    'host': parsed['host'],
                    'session': parsed.get('session') or '',
                    'ws_id': parsed.get('ws_id') or '',
                    'ws_name': '',
                    'is_placeholder': False,
                    'exec_cmd': parsed.get('exec_cmd') or '',
                }
            return None
        if _is_our_reattach_script(tokens[script_idx]):
            return parse_reattach_argv(tokens[script_idx + 1:])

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


def get_window_launch_argv(window: Any) -> list[str] | None:
    """Return a Kitty window's immutable launch argv (`child.argv` preferred; `window.cmdline` fallback).

    Returns `None` if no launch argv is available yet (e.g. child not populated),
    signaling callers NOT to negative-cache this window yet (C-1).
    """
    if window is None:
        return None
    child = getattr(window, 'child', None)
    if child is not None:
        argv = getattr(child, 'argv', None)
        if argv:
            return [str(x) for x in argv]
        # Fallback only if child has no `.argv` attribute (e.g. unit-test stubs)
        if not hasattr(child, 'argv'):
            cl = getattr(child, 'cmdline', None)
            if cl:
                return [str(x) for x in cl]
        return None
    cl = getattr(window, 'cmdline', None)
    if cl:
        return [str(x) for x in cl]
    return None


def extract_cmdline_identity(window: Any) -> dict[str, Any] | None:
    """Inspect a Kitty window's immutable launch argv (NOT user_vars or live pre-exec cmdline)."""
    argv = get_window_launch_argv(window)
    if not argv:
        return None
    return extract_identity_from_cmdline(argv)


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
    """Validate an OSC/reported CWD: must be an absolute `/` path with no control/surrogate chars."""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or len(s) > 4096 or not s.startswith('/'):
        return None
    for ch in s:
        o = ord(ch)
        if o < 0x20 or (0x7F <= o <= 0x9F) or (0xD800 <= o <= 0xDFFF) or ch in ('\u2028', '\u2029'):
            return None
    return s


# POSIX sh snippet (safe inside single-quoted `sh -c '...'` scripts; zero single quotes).
# When a Linux FUSE daemon restarts/remounts, `readlink /proc/<pid>/cwd` for processes holding
# an old detached dentry returns a mount-root-relative path (missing the mountpoint prefix).
# When `[ ! -d "$d" ]`, re-prefix against live `fuse` / `fuse.*` mountpoints from `/proc/mounts`.
REMOTE_FIX_DETACHED_CWD_SH = (
    '_fmps=""; '
    '_fix_cwd() { '
    '_rcwd="$1"; '
    'case "$_rcwd" in /*) ;; *) return ;; esac; '
    '[ -d "$_rcwd" ] && return; '
    'case "$_rcwd" in *" (deleted)") return ;; esac; '
    'if [ -z "$_fmps" ]; then '
    '_fmps=$(awk "(\\$3 == \\"fuse\\" || \\$3 ~ /^fuse\\./) && \\$2 != \\"/\\" {print \\$2}" "${KMUX_PROC_MOUNTS:-/proc/mounts}" 2>/dev/null || true); '
    '[ -z "$_fmps" ] && _fmps="-"; '
    'fi; '
    'if [ "$_fmps" != "-" ]; then '
    'while IFS= read -r _mp; do '
    '[ -n "$_mp" ] || continue; '
    'case "$_mp" in *\\\\040*) _mp=$(printf "%b" "$_mp" 2>/dev/null || printf "%s" "$_mp") ;; esac; '
    'if [ -d "${_mp}${_rcwd}" ]; then _rcwd="${_mp}${_rcwd}"; return; fi; '
    'done <<_KMUX_FUSE_EOF\n$_fmps\n_KMUX_FUSE_EOF\n'
    'fi; '
    '}; '
)


def read_fuse_mountpoints(mounts_path: str = '/proc/mounts') -> tuple[str, ...]:
    """Return active non-root `fuse` / `fuse.*` mountpoint paths from `/proc/mounts`."""
    out: list[str] = []
    seen: set[str] = set()
    try:
        with open(mounts_path, encoding='utf-8', errors='replace') as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3:
                    continue
                fstype = parts[2]
                if fstype != 'fuse' and not fstype.startswith('fuse.'):
                    continue
                mp = (
                    parts[1]
                    .replace('\\040', ' ')
                    .replace('\\011', '\t')
                    .replace('\\134', '\\')
                    .rstrip('/')
                )
                if mp and mp.startswith('/') and mp not in seen:
                    seen.add(mp)
                    out.append(mp)
    except OSError:
        return ()
    return tuple(out)


def resolve_detached_fuse_cwd(
    cwd: str,
    *,
    fuse_mounts: Sequence[str] | None = None,
    isdir_fn: Any = os.path.isdir,
    mounts_path: str = '/proc/mounts',
) -> str:
    """Re-prefix a mount-relative `/proc/<pid>/cwd` path after a FUSE remount/restart."""
    if not cwd or not cwd.startswith('/') or cwd.endswith(' (deleted)'):
        return cwd
    try:
        if isdir_fn(cwd):
            return cwd
    except OSError:
        pass
    mounts = fuse_mounts if fuse_mounts is not None else read_fuse_mountpoints(mounts_path)
    for raw_mp in mounts:
        mp = (raw_mp or '').rstrip('/')
        if not mp or not mp.startswith('/'):
            continue
        cand = f'{mp}{cwd}'
        try:
            if isdir_fn(cand):
                return cand
        except OSError:
            continue
    return cwd


def extract_osc7_cwd(raw: Any) -> str | None:
    """Parse an OSC 7 URL (`file://host/path`, `kitty-shell-cwd://host/path`) or raw path into a clean CWD."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode('utf-8', 'replace')
        except Exception:
            return None
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.startswith('kitty-shell-cwd://'):
        # Kitty's kitty-shell-cwd:// URI carries a raw (non-percent-encoded) path after the host.
        parts = text.split('/', 3)
        if len(parts) < 4:
            return None
        return sanitize_cwd('/' + parts[3])
    if text.startswith('file://'):
        try:
            parsed = urlsplit(text)
            path = unquote(parsed.path or '')
        except ValueError:
            return None
        return sanitize_cwd(path)
    return sanitize_cwd(text)


def detect_remote_context(window: Any) -> dict[str, str | None]:
    """Return `{'host': str|None, 'session': str|None, 'cwd': str|None}` for a Kitty window.

    Identity (`host`, `session`) is resolved ONLY from the trusted Kitty-side pane
    registry and immutable launch argv (plus foreground process detection) — NEVER
    from untrusted OSC-writable user vars.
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
        screen = getattr(window, 'screen', None)
        reported = getattr(screen, 'last_reported_cwd', None) if screen is not None else None
        if not reported:
            reported = getattr(window, 'last_reported_cwd', None)
        if not reported:
            child = getattr(window, 'child', None)
            if child is not None:
                reported = getattr(child, 'last_reported_cwd', None)
        cwd = extract_osc7_cwd(reported)

    ws_meta = registry.get_workspace_for_window(window)
    if ws_meta and ssh_util.is_local_host(ws_meta.get('host')):
        host = ssh_util.LOCAL_HOST_ALIAS

    return {'host': host, 'session': session, 'cwd': cwd}
