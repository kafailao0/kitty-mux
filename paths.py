"""Centralized lazy state-path resolution for kitty_mux.

Every path is computed lazily on call and honours ``KITTY_MUX_STATE_DIR`` and
``KITTY_MUX_WORKSPACES_DIR`` so tests and isolated runs never touch the user's
live ``~/.local/state/kitty`` or ``~/.local/state/kitty-mux`` directories.
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
from contextlib import suppress


def state_dir() -> str:
    """Return the kitty_mux state directory (default ``~/.local/state/kitty``)."""
    override = (os.environ.get('KITTY_MUX_STATE_DIR') or '').strip()
    if override:
        return os.path.expanduser(override)
    return os.path.expanduser('~/.local/state/kitty')


def ensure_state_dir() -> str:
    """Ensure ``state_dir()`` exists with mode 0700 and return its path."""
    d = state_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def state_path(filename: str) -> str:
    """Return ``<state_dir>/<filename>``."""
    return os.path.join(state_dir(), filename)


def workspaces_dir() -> str:
    """Return the local workspace manifest directory."""
    override = (os.environ.get('KITTY_MUX_WORKSPACES_DIR') or '').strip()
    if override:
        return os.path.expanduser(override)
    return os.path.expanduser('~/.local/state/kitty-mux/workspaces')


def pane_vars_dir() -> str:
    """Return the local persisted pane-vars directory."""
    override = (os.environ.get('KITTY_MUX_PANE_VARS_DIR') or '').strip()
    if override:
        return os.path.expanduser(override)
    return os.path.expanduser('~/.local/state/kitty-mux/pane-vars')


def safe_host_slug(host: str) -> str:
    """Return a filesystem-safe, bounded slug for a host string."""
    h = (host or '').strip()
    if not h:
        return 'local'
    clean = re.sub(r'[^a-zA-Z0-9._-]', '_', h)
    if len(clean) > 36:
        digest = hashlib.sha256(h.encode('utf-8')).hexdigest()[:8]
        clean = f'{clean[:27]}_{digest}'
    return clean


def open_workspaces_path() -> str:
    return state_path('open-workspaces.json')


def session_colors_path() -> str:
    return state_path('session-colors.json')


def session_orders_path() -> str:
    return state_path('session-orders.json')


def session_prefill_path() -> str:
    return state_path('session-prefill.json')


def logout_prefill_path() -> str:
    return state_path('logout-prefill.json')


def remote_ws_cache_path() -> str:
    return state_path('remote-ws-cache.json')


def registry_snapshot_path(kitty_pid: int | None = None) -> str:
    pid = int(kitty_pid or os.getpid())
    return state_path(f'registry-{pid}.json')


def ctl_sock_path(host: str, kitty_pid: int | None = None) -> str:
    pid = int(kitty_pid or os.getpid())
    return state_path(f'kmux-ctl-{pid}-{safe_host_slug(host)}.sock')


def ssh_wait_marker_path(pid: int | None = None) -> str:
    return state_path(f'ssh-wait-{int(pid or os.getpid())}')


def ssh_pause_marker_path(pid: int | None = None) -> str:
    return state_path(f'ssh-wait-{int(pid or os.getpid())}.pause')


def ssh_reset_paths(key: str) -> tuple[str, str]:
    safe = safe_host_slug(key)
    return (
        state_path(f'ssh-reset-{safe}.lock'),
        state_path(f'ssh-reset-{safe}.stamp'),
    )


def ssh_connect_paths(key: str) -> tuple[str, str]:
    safe = safe_host_slug(key)
    return (
        state_path(f'ssh-connect-{safe}.lock'),
        state_path(f'ssh-connect-{safe}.fail'),
    )


def hotkeys_cache_path(source_path: str) -> str:
    """Return local offline-fallback cache path for an external Markdown cheatsheet."""
    norm = os.path.abspath(os.path.expanduser(str(source_path or '').strip()))
    digest = hashlib.sha256(norm.encode('utf-8')).hexdigest()[:12]
    return state_path(f'hotkeys-md-cache-{digest}.md')


def panel_paths(kind: str, kitty_pid: int) -> dict[str, str]:
    kpid = int(kitty_pid)
    if kind == 'hotkeys':
        prefix = 'hotkeys-panel'
    elif kind == 'sp' or not kind:
        prefix = 'sp-panel'
    else:
        prefix = kind if kind.endswith('-panel') else f'{kind}-panel'
    return {
        'pid': state_path(f'{prefix}-{kpid}.pid'),
        'rc_sock': state_path(f'{prefix}-rc-{kpid}.sock'),
        'visible': state_path(f'{prefix}-visible-{kpid}'),
        'host': state_path(f'{prefix}-host-{kpid}'),
        'tabs': state_path(f'{prefix}-tabs-{kpid}.json'),
        'context': state_path(f'{prefix}-ctx-{kpid}.json'),
    }


def _pid_is_dead(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
        return False
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    except OSError as exc:
        return exc.errno == errno.ESRCH


def gc_dead_pid_files(prefix: str, suffix: str) -> int:
    """Remove leftover ``<prefix><dead_pid><suffix>`` files in ``state_dir()``.

    Only unlinks files whose embedded numeric PID definitely does not exist
    (``ESRCH``). Returns the number of removed files.
    """
    d = state_dir()
    if not os.path.isdir(d):
        return 0
    removed = 0
    pat = re.compile(r'^' + re.escape(prefix) + r'(\d+)' + re.escape(suffix) + r'\Z')
    try:
        names = os.listdir(d)
    except OSError:
        return 0
    for name in names:
        m = pat.match(name)
        if not m:
            continue
        pid = int(m.group(1))
        if not _pid_is_dead(pid):
            continue
        with suppress(OSError):
            os.unlink(os.path.join(d, name))
            removed += 1
    return removed
