#!/usr/bin/env python3
"""kmux — Catppuccin Mocha Workspace Manager CLI & TUI for Kitty + shpool."""

from __future__ import annotations

import argparse
import base64
from contextlib import suppress
import ctypes
from dataclasses import dataclass
import glob
import json
import os
import re
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import termios
import threading
import time
import tty
import unicodedata
from typing import Any

_PKG_DIR = os.path.dirname(os.path.realpath(__file__))
_PKG_PARENT = os.path.dirname(_PKG_DIR)
if _PKG_PARENT not in sys.path:
    sys.path.insert(0, _PKG_PARENT)
from kitty_mux import config as mux_config
from kitty_mux import mux as shpool_mux
from kitty_mux import state as shpool_state


def _display_host(host: str) -> str:
    h = (host or '').strip()
    if not h:
        return ''
    aliases = ((mux_config.load_config().get('statusbar') or {}).get('host_aliases') or {})
    if isinstance(aliases, dict) and h in aliases and aliases[h]:
        return str(aliases[h]).strip()
    return h


def _find_kitten() -> str:
    found = shutil.which('kitten')
    if found:
        return found
    for cand in (
        '/opt/homebrew/bin/kitten',
        '/usr/local/bin/kitten',
        '/Applications/kitty.app/Contents/MacOS/kitten',
        '/usr/bin/kitten',
    ):
        if os.path.exists(cand) and os.access(cand, os.X_OK):
            return cand
    return 'kitten'


from kitty_mux import json_store as mux_json_store
from kitty_mux import manifest as mux_manifest
from kitty_mux import paths as mux_paths
from kitty_mux import registry as mux_registry
from kitty_mux import remote_context as mux_remote_ctx
from kitty_mux import ssh_util as mux_ssh_util
from kitty_mux import zmx as mux_zmx

KITTEN_BIN = _find_kitten()

RESERVED_SUBCOMMANDS = frozenset({
    'ls', 'list', 'attach', 'a', 'new', 'rename', 'mv', 'kill', 'rm', 'status', 'reset',
})


# --- Catppuccin Mocha palette ---

def _fg(r: int, g: int, b: int) -> str:
    return f'\033[38;2;{r};{g};{b}m'


def _bg(r: int, g: int, b: int) -> str:
    return f'\033[48;2;{r};{g};{b}m'


RST = '\033[0m'
BOLD = '\033[1m'
DIM = '\033[2m'

FG_CRUST = _fg(0x11, 0x11, 0x1B)
FG_SURFACE0 = _fg(0x31, 0x32, 0x44)
FG_SURFACE1 = _fg(0x45, 0x47, 0x5A)
FG_OVERLAY0 = _fg(0x6C, 0x70, 0x86)
FG_SUBTEXT0 = _fg(0xA6, 0xAD, 0xC8)
FG_TEXT = _fg(0xCD, 0xD6, 0xF4)
FG_BLUE = _fg(0x89, 0xB4, 0xFA)
FG_LAVENDER = _fg(0xB4, 0xBE, 0xFE)
FG_MAUVE = _fg(0xCB, 0xA6, 0xF7)
FG_GREEN = _fg(0xA6, 0xE3, 0xA1)
FG_TEAL = _fg(0x94, 0xE2, 0xD5)
FG_PEACH = _fg(0xFA, 0xB3, 0x87)
FG_PINK = _fg(0xF5, 0xC2, 0xE7)
FG_MAROON = _fg(0xEB, 0xA0, 0xAC)
FG_YELLOW = _fg(0xF9, 0xE2, 0xAF)
FG_RED = _fg(0xF3, 0x8B, 0xA8)

BG_SURFACE0 = _bg(0x31, 0x32, 0x44)
BG_MAUVE = _bg(0xCB, 0xA6, 0xF7)

_COLOR_FG: dict[str, str] = {
    'blue': FG_BLUE,
    'mauve': FG_MAUVE,
    'green': FG_GREEN,
    'peach': FG_PEACH,
    'pink': FG_PINK,
    'lavender': FG_LAVENDER,
    'maroon': FG_MAROON,
    'teal': FG_TEAL,
}
_COLOR_BG: dict[str, str] = {
    'blue': _bg(0x89, 0xB4, 0xFA),
    'mauve': _bg(0xCB, 0xA6, 0xF7),
    'green': _bg(0xA6, 0xE3, 0xA1),
    'peach': _bg(0xFA, 0xB3, 0x87),
    'pink': _bg(0xF5, 0xC2, 0xE7),
    'lavender': _bg(0xB4, 0xBE, 0xFE),
    'maroon': _bg(0xEB, 0xA0, 0xAC),
    'teal': _bg(0x94, 0xE2, 0xD5),
}

_ANSI_RE = re.compile(r'\033\[[0-9;?]*[A-Za-z]')


def _char_width(ch: str) -> int:
    if not ch or unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ('W', 'F') else 1


def _vis_len(s: str) -> int:
    return sum(_char_width(ch) for ch in _ANSI_RE.sub('', s))


def _truncate_plain(s: str, max_w: int) -> str:
    if max_w <= 0:
        return ''
    if _vis_len(s) <= max_w:
        return s
    if max_w == 1:
        return '…'
    out: list[str] = []
    w = 0
    limit = max_w - 1
    for ch in s:
        cw = _char_width(ch)
        if w + cw > limit:
            break
        out.append(ch)
        w += cw
    return ''.join(out) + '…'


def _wrap_plain(text: str, width: int) -> list[str]:
    if width <= 4:
        return [_truncate_plain(text, max(1, width))]
    lines: list[str] = []
    for raw_line in text.splitlines() or ['']:
        words = raw_line.split()
        if not words:
            lines.append('')
            continue
        cur = ''
        for word in words:
            if not cur:
                cur = word if _vis_len(word) <= width else _truncate_plain(word, width)
            elif _vis_len(cur) + 1 + _vis_len(word) <= width:
                cur = f'{cur} {word}'
            else:
                lines.append(cur)
                cur = word if _vis_len(word) <= width else _truncate_plain(word, width)
        if cur:
            lines.append(cur)
    return lines


def _pad_box_line(content: str, inner_w: int, bg: str = '') -> str:
    pad = max(0, inner_w - _vis_len(content))
    if bg:
        return f'{bg}{content}{bg}{" " * pad}{RST}'
    return f'{content}{" " * pad}{RST}'


# --- SSH host discovery ---

@dataclass
class HostEntry:
    alias: str
    hostname: str = ''
    user: str = ''
    port: str = ''

    @property
    def subtitle(self) -> str:
        target = self.hostname if (self.hostname and self.hostname != self.alias) else ''
        if self.user and target:
            base = f'{self.user}@{target}'
        elif self.user:
            base = f'{self.user}@{self.alias}'
        else:
            base = target
        if self.port and self.port != '22':
            return f'{base}:{self.port}' if base else f':{self.port}'
        return base


def _split_ssh_directive(line: str) -> tuple[str, str]:
    s = line.strip()
    if not s or s.startswith('#'):
        return ('', '')
    m = re.match(r'^([A-Za-z][A-Za-z0-9]*)\s*(?:=|\s+)\s*(.+)$', s)
    if not m:
        return ('', '')
    return (m.group(1).lower(), m.group(2).strip())


def _parse_ssh_config_file(
    path: str,
    entries: dict[str, HostEntry],
    order: list[str],
    visited: set[str],
) -> None:
    real = os.path.realpath(path)
    if real in visited:
        return
    visited.add(real)
    ssh_dir = os.path.expanduser('~/.ssh')
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            lines = f.readlines()
    except OSError:
        return
    current_aliases: list[str] = []
    for line in lines:
        key, val = _split_ssh_directive(line)
        if not key:
            continue
        if key == 'include':
            for raw_pat in val.split():
                pat = os.path.expanduser(raw_pat.strip('"').strip("'"))
                if not os.path.isabs(pat):
                    pat = os.path.join(ssh_dir, pat)
                for matched in sorted(glob.glob(pat)):
                    if os.path.isfile(matched):
                        _parse_ssh_config_file(matched, entries, order, visited)
        elif key == 'host':
            current_aliases = []
            for tok in val.split():
                tok = tok.strip('"').strip("'")
                if not tok or any(ch in tok for ch in '*?!'):
                    continue
                if tok not in entries:
                    entries[tok] = HostEntry(alias=tok)
                    order.append(tok)
                current_aliases.append(tok)
        elif key == 'match':
            current_aliases = []
        elif current_aliases:
            clean_val = val.strip('"').strip("'")
            if key == 'hostname':
                for a in current_aliases:
                    if not entries[a].hostname:
                        entries[a].hostname = clean_val
            elif key == 'user':
                for a in current_aliases:
                    if not entries[a].user:
                        entries[a].user = clean_val
            elif key == 'port':
                for a in current_aliases:
                    if not entries[a].port:
                        entries[a].port = clean_val


def discover_ssh_hosts() -> list[HostEntry]:
    entries: dict[str, HostEntry] = {}
    order: list[str] = []
    if shpool_mux.find_local_shpool():
        local_name = socket.gethostname().split('.', 1)[0] or 'this machine'
        entries[shpool_mux.LOCAL_HOST_ALIAS] = HostEntry(
            alias=shpool_mux.LOCAL_HOST_ALIAS,
            hostname=f'{local_name} (this machine)',
            user=os.environ.get('USER') or '',
        )
        order.append(shpool_mux.LOCAL_HOST_ALIAS)
    _parse_ssh_config_file(os.path.expanduser('~/.ssh/config'), entries, order, set())
    return [entries[a] for a in order]


def _known_ssh_hosts() -> set[str]:
    return {e.alias for e in discover_ssh_hosts()}


def reset_control_master(host: str) -> str:
    if shpool_mux.is_local_host(host):
        return 'local: direct local zmx (no SSH ControlMaster)'
    try:
        argv = mux_ssh_util.ssh_argv(host, options=('-O', 'exit'))
    except ValueError as err:
        return f'Invalid host: {err}'
    parts: list[str] = []
    try:
        res = subprocess.run(argv, capture_output=True, text=True, timeout=4.0, check=False)
        msg = (res.stderr or res.stdout).strip()
        if res.returncode == 0:
            parts.append(f'Closed ControlMaster for {host}' + (f' ({msg})' if msg else ''))
        else:
            parts.append(f'No active ControlMaster for {host}' + (f' ({msg})' if msg else ''))
    except Exception as err:
        parts.append(f'ControlMaster reset failed for {host}: {err}')

    removed = mux_ssh_util.unlink_dead_cm_sockets()
    if removed:
        parts.append(f'Removed {len(removed)} stale socket(s)')
    return '; '.join(parts)


# --- Kitty workspace dispatch helpers ---

_KITTY_TO: str = ''


def _activate_macos_pid(pid: int) -> bool:
    """Explicitly return macOS focus to parent Kitty after closing the floating popup."""
    if sys.platform != 'darwin' or pid <= 1:
        return False
    try:
        objc = ctypes.CDLL('/usr/lib/libobjc.A.dylib')
        with suppress(OSError):
            ctypes.CDLL('/System/Library/Frameworks/AppKit.framework/AppKit')
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        msg_pid = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int)(('objc_msgSend', objc))
        msg_act = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint64)(('objc_msgSend', objc))
        cls = objc.objc_getClass(b'NSRunningApplication')
        sel_pid = objc.sel_registerName(b'runningApplicationWithProcessIdentifier:')
        sel_act = objc.sel_registerName(b'activateWithOptions:')
        if cls:
            app = msg_pid(cls, sel_pid, int(pid))
            if app:
                return bool(msg_act(app, sel_act, 2))
    except Exception:
        pass
    return False


def _send_panel_rc(rc_sock: str, cmd: str, payload: dict[str, Any] | None = None, no_response: bool = False) -> bool:
    if not rc_sock or not os.path.exists(rc_sock):
        return False
    req: dict[str, Any] = {'cmd': cmd, 'version': [0, 40, 0]}
    if payload:
        req['payload'] = payload
    if no_response:
        req['no_response'] = True
    frame = b'\x1bP@kitty-cmd' + json.dumps(req, separators=(',', ':')).encode('utf-8') + b'\x1b\\'
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(0.8)
            s.connect(rc_sock)
            s.sendall(frame)
            if not no_response:
                with suppress(OSError):
                    s.recv(4096)
        return True
    except OSError:
        return False


def _kitty_action(action_args: list[str]) -> tuple[bool, str]:
    target_to = _KITTY_TO or os.environ.get('KMUX_KITTY_TO') or os.environ.get('SP_KITTY_TO', '')
    if not target_to and not os.environ.get('KITTY_WINDOW_ID'):
        return (False, 'Not running inside Kitty')
    cmd = [KITTEN_BIN, '@']
    if target_to:
        cmd.extend(['--to', target_to])
    # E-1: kitten @ action joins args with spaces and parses via Kitty's shlex-like
    # key-action parser; quote every arg so empty strings, spaces, and apostrophes round-trip.
    quoted_args = [shlex.quote(str(a)) for a in action_args]
    cmd.extend(['action', 'kitten', 'kitty_mux/kitten.py', *quoted_args])
    pass_fds: tuple[int, ...] = ()
    listen_on = target_to or os.environ.get('KITTY_LISTEN_ON', '')
    if listen_on.startswith('fd:'):
        with suppress(ValueError):
            pass_fds = (int(listen_on.split(':', 1)[1]),)
    res = subprocess.run(cmd, capture_output=True, text=True, check=False, pass_fds=pass_fds)
    if res.returncode == 0:
        return (True, '')
    err = (res.stderr or res.stdout or '').strip() or f'kitten @ exited {res.returncode}'
    if 'remote control' in err.lower() and not listen_on:
        return (False, 'Kitty remote control not active (restart Kitty once to enable listen_on)')
    return (False, err.splitlines()[0])


def _check_kitty_rc() -> tuple[bool, str]:
    """Verify Kitty remote control is reachable BEFORE dispatching any workspace mutation (P0-4)."""
    target_to = _KITTY_TO or os.environ.get('KMUX_KITTY_TO') or os.environ.get('SP_KITTY_TO', '')
    listen_on = target_to or os.environ.get('KITTY_LISTEN_ON', '')
    if not listen_on and not os.environ.get('KITTY_WINDOW_ID'):
        return (False, 'Not running inside Kitty (or Kitty remote control not active)')
    cmd = [KITTEN_BIN, '@']
    if target_to:
        cmd.extend(['--to', target_to])
    cmd.append('ls')
    pass_fds: tuple[int, ...] = ()
    if listen_on.startswith('fd:'):
        with suppress(ValueError):
            pass_fds = (int(listen_on.split(':', 1)[1]),)
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=2.0, pass_fds=pass_fds)
    except Exception as err:
        return (False, str(err))
    if res.returncode == 0:
        return (True, '')
    err = (res.stderr or res.stdout or '').strip() or f'kitten @ ls exited {res.returncode}'
    if 'remote control' in err.lower() and not listen_on:
        return (False, 'Kitty remote control not active (restart Kitty once to enable listen_on)')
    return (False, err.splitlines()[0])


def move_workspace_os_window_in_kitty(
    src_os_wid: int,
    session_name: str,
    target_os_wid: str = 'new',
    focus_tab_idx: int | None = None,
) -> tuple[bool, str]:
    """Move a live workspace's tabs to another OS window without claiming or rebuilding (P0-5)."""
    ok_rc, rc_err = _check_kitty_rc()
    if not ok_rc:
        return (False, rc_err)
    args = ['move_workspace_os_window', str(src_os_wid), session_name, target_os_wid or 'new']
    if focus_tab_idx is not None:
        args.append(str(int(focus_tab_idx)))
    return _kitty_action(args)


def open_workspace_in_kitty(
    host: str,
    ws_id: str,
    target_os_wid: str = 'current',
    focus_tab_idx: int | None = None,
    force_move: bool = False,
    *,
    src_os_wid: int | None = None,
    session_name: str = '',
) -> tuple[bool, str]:
    """Dispatch workspace attach/move intent to Kitty — Kitty main process is the SOLE claimer (P0-4)."""
    ok_rc, rc_err = _check_kitty_rc()
    if not ok_rc:
        return (False, rc_err)
    if force_move and src_os_wid is not None and session_name:
        args = ['move_workspace_os_window', str(src_os_wid), session_name, target_os_wid or 'new']
        if focus_tab_idx is not None:
            args.append(str(int(focus_tab_idx)))
        return _kitty_action(args)
    args = ['attach_workspace', host, ws_id, target_os_wid or 'current']
    if focus_tab_idx is not None:
        args.append(str(int(focus_tab_idx)))
    return _kitty_action(args)


def create_workspace_in_kitty(
    host: str,
    name: str,
    remote_dir: str = '',
    target_os_wid: str = 'current',
) -> tuple[bool, str]:
    """Dispatch workspace creation intent to Kitty — Kitty main process is the SOLE creator (P0-4)."""
    ok_rc, rc_err = _check_kitty_rc()
    if not ok_rc:
        return (False, rc_err)
    return _kitty_action(['new_workspace', host, name or 'main', remote_dir or '', target_os_wid or 'current'])


def switch_session_in_kitty(
    os_wid: int,
    session_name: str,
    tab_id: int | None = None,
) -> tuple[bool, str]:
    action_args = ['switch_session', str(os_wid), session_name]
    if tab_id is not None:
        action_args.append(str(tab_id))
    return _kitty_action(action_args)


def detach_session_in_kitty(os_wid: int, session_name: str) -> tuple[bool, str]:
    return _kitty_action(['detach_session', str(os_wid), session_name])


def reorder_session_in_kitty(os_wid: int, session_name: str, direction: str) -> tuple[bool, str]:
    return _kitty_action(['reorder_session', str(os_wid), session_name, direction])


def move_tab_to_session_in_kitty(
    target_os_wid: int,
    target_session_name: str,
    tab_id: int,
) -> tuple[bool, str]:
    return _kitty_action(['move_tab_to_session', str(target_os_wid), target_session_name, str(tab_id)])


def set_session_color_in_kitty(session_name: str, color: str) -> tuple[bool, str]:
    shpool_state.set_session_color(session_name, color)
    return _kitty_action(['set_session_color', session_name, color])


def _short_cwd(path: str) -> str:
    p = (path or '').strip()
    if not p:
        return ''
    parts = [seg for seg in p.split('/') if seg]
    if not parts:
        return '/'
    if len(parts) >= 2 and parts[0] in ('home', 'Users'):
        rel = parts[2:]
        if not rel:
            return '~'
        return '~/' + '/'.join(rel[-2:])
    return '/'.join(parts[-2:]) if len(parts) > 1 else parts[0]


ICON_TABS = '\U000f04e9'      # 󰓩
ICON_PANES = '\uebc8'         # 
ICON_WIN = '\uf2d0'           # 
ICON_SYNC = '\U000f0450'      # 󰑐
ICON_DETACHED = '\U000f0338'  # 󰌸
ICON_OWNER = '\U000f0004'     # 󰀄
ICON_REMOTE = '\U000f08c0'    # 󰣀
ICON_LOCAL_FALLBACK = '\U000f0322'  # 󰌢

REMOTE_OS_ICONS = {
    'ubuntu': '\uf31b',
    'debian': '\uf306',
    'arch': '\uf303',
    'cachyos': '\uf303',
    'endeavouros': '\uf322',
    'manjaro': '\uf312',
    'fedora': '\uf30a',
    'nixos': '\uf313',
    'alpine': '\uf300',
    'darwin': '\uf179',
    'macos': '\uf179',
    'linux': '\uf17c',
}


def _detect_local_os_icon() -> str:
    if sys.platform == 'darwin':
        return REMOTE_OS_ICONS['darwin']
    try:
        if os.path.exists('/etc/os-release'):
            os_id = ''
            id_like: list[str] = []
            with open('/etc/os-release', encoding='utf-8') as f:
                for line in f:
                    if line.startswith('ID='):
                        os_id = re.sub(r'[^a-zA-Z0-9._-]', '', line.split('=', 1)[1]).lower()
                    elif line.startswith('ID_LIKE='):
                        raw = line.split('=', 1)[1].strip().strip('"').strip("'")
                        id_like = [tok.lower() for tok in raw.split() if tok]
            if os_id in REMOTE_OS_ICONS:
                return REMOTE_OS_ICONS[os_id]
            for like in id_like:
                if like in REMOTE_OS_ICONS:
                    return REMOTE_OS_ICONS[like]
    except OSError:
        pass
    if sys.platform.startswith('linux'):
        return REMOTE_OS_ICONS['linux']
    return ICON_LOCAL_FALLBACK


ICON_LOCAL = _detect_local_os_icon()


def _os_icon_for_host(host: str, os_id: str = '') -> str:
    if host == 'local' or shpool_state.is_local_host(host):
        return ICON_LOCAL
    oid = (os_id or '').strip().lower()
    if oid:
        if oid in REMOTE_OS_ICONS:
            return REMOTE_OS_ICONS[oid]
        for key, icon in REMOTE_OS_ICONS.items():
            if key in oid:
                return icon
    hlow = (host or '').strip().lower()
    for key, icon in REMOTE_OS_ICONS.items():
        if key in hlow:
            return icon
    return ICON_REMOTE


REMOTE_WS_CACHE_TTL = 60.0


def _load_remote_ws_cache() -> tuple[dict[str, list[dict[str, Any]]], dict[str, str]]:
    try:
        data = mux_json_store.read_json(mux_paths.remote_ws_cache_path())
        if not isinstance(data, dict):
            return ({}, {})
        now = time.time()
        ws_out: dict[str, list[dict[str, Any]]] = {}
        os_out: dict[str, str] = {}
        for host, entry in data.items():
            if not isinstance(entry, dict):
                continue
            ts = float(entry.get('ts') or 0.0)
            rows = entry.get('workspaces')
            oid = (entry.get('os_id') or '').strip().lower()
            if oid:
                os_out[str(host)] = oid
            if isinstance(rows, list) and (now - ts) <= REMOTE_WS_CACHE_TTL:
                ws_out[str(host)] = rows
        return (ws_out, os_out)
    except Exception:
        return ({}, {})


def _save_remote_ws_cache(
    by_host: dict[str, list[dict[str, Any]]],
    os_by_host: dict[str, str] | None = None,
) -> None:
    try:
        now = time.time()
        os_map = os_by_host or {}
        all_hosts = set(by_host.keys()) | set(os_map.keys())
        payload = {
            h: {
                'ts': now,
                'workspaces': by_host.get(h, []),
                'os_id': os_map.get(h, ''),
            }
            for h in all_hosts
        }
        mux_json_store.atomic_write_json(mux_paths.remote_ws_cache_path(), payload, separators=(',', ':'))
    except Exception:
        pass


def _list_remote_workspaces_passive(host: str) -> tuple[list[dict[str, Any]] | None, str]:
    """List remote workspaces ONLY if ControlMaster is already alive (never wakes sleeping hosts)."""
    if not host or shpool_state.is_local_host(host):
        return (None, '')
    if not shpool_state.is_control_master_alive(host):
        return (None, '')
    ok, data, _err = shpool_mux._run_remote_mux(
        host,
        ['list'],
        timeout=2.5,
        batch_mode=True,
        allow_wake=False,
    )
    if not ok:
        return (None, '')
    rows = data.get('workspaces')
    os_id = (data.get('os_id') or '').strip().lower()
    return (rows if isinstance(rows, list) else None, os_id)


def query_host_tree(
    current_os_wid: int | None = None,
    remote_ws_by_host: dict[str, list[dict[str, Any]]] | None = None,
    remote_os_by_host: dict[str, str] | None = None,
    *,
    registry_file: str = '',
    registry_token: str = '',
    parent_kitty_pid: int = 0,
) -> tuple[list[dict[str, Any]], str | None, str | None]:
    """Build Group-by-Host tree combining live Kitty windows, local zmx workspaces, and cached/remote workspaces.

    Returns ``(groups, hard_error, snapshot_warning)`` so a missing/stale registry
    snapshot renders as a banner above the tree instead of hiding the tree (D-2).
    """
    target_to = _KITTY_TO or os.environ.get('KMUX_KITTY_TO') or os.environ.get('SP_KITTY_TO', '')
    cmd = [KITTEN_BIN, '@']
    if target_to:
        cmd.extend(['--to', target_to])
    cmd.append('ls')
    pass_fds: tuple[int, ...] = ()
    listen_on = target_to or os.environ.get('KITTY_LISTEN_ON', '')
    if listen_on.startswith('fd:'):
        with suppress(ValueError):
            pass_fds = (int(listen_on.split(':', 1)[1]),)
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=2.0, pass_fds=pass_fds)
    except Exception as exc:
        return ([], str(exc), None)
    if res.returncode != 0:
        err = (res.stderr or res.stdout or '').strip() or f'kitten @ ls exited {res.returncode}'
        return ([], err.splitlines()[0], None)
    try:
        os_windows = json.loads(res.stdout)
    except Exception as exc:
        return ([], f'parse ls failed: {exc}', None)

    # Load Kitty's authoritative workspace & pane registry snapshot (C-2 / D-2).
    # NEVER key on $KITTY_PID inside `kitten panel` (that is the panel's own PID!).
    reg_panes: dict[str, dict[str, Any]] = {}
    reg_ws_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    snap_pid: int | None = parent_kitty_pid if parent_kitty_pid > 1 else None
    if snap_pid is None and listen_on:
        m_kpid = re.search(r'kitty-(\d+)$', listen_on)
        if m_kpid:
            snap_pid = int(m_kpid.group(1))
    if snap_pid is None and not target_to:
        kpid_env = os.environ.get('KITTY_PID', '').strip()
        if kpid_env.isdigit():
            snap_pid = int(kpid_env)

    snap = mux_registry.read_registry_snapshot(
        kitty_pid=snap_pid,
        path=(registry_file or None),
        expected_token=(registry_token or None),
    )
    snapshot_verified = isinstance(snap, dict)
    snapshot_warning: str | None = None
    if snapshot_verified:
        if isinstance(snap.get('panes'), dict):
            reg_panes = snap['panes']
        for wsr in (snap.get('workspaces') or []):
            if isinstance(wsr, dict) and wsr.get('host') and wsr.get('ws_id'):
                reg_ws_by_key[(str(wsr['host']), str(wsr['ws_id']))] = wsr
    else:
        snapshot_warning = 'Registry snapshot unavailable/stale — attached actions gated (press r)'

    # host -> list of session dicts
    by_host: dict[str, list[dict[str, Any]]] = {}
    host_os: dict[str, str] = dict(remote_os_by_host or {})
    open_ws_keys: set[tuple[str, str]] = set()
    focused_hosts: set[str] = set()
    win_num = 0

    for ow in os_windows:
        if not isinstance(ow, dict):
            continue
        ow_id = ow.get('id')
        if not isinstance(ow_id, int):
            continue
        tabs = ow.get('tabs') or []
        if not tabs:
            continue
        win_num += 1
        is_current = (current_os_wid is not None and ow_id == current_os_wid) or (
            current_os_wid is None and bool(ow.get('is_focused'))
        )

        shpool_groups: dict[tuple[str, str], dict[str, Any]] = {}
        local_group: dict[str, Any] | None = None

        for t in tabs:
            t_id = t.get('id')
            t_active = bool(t.get('is_active'))
            t_title = (t.get('title') or '').strip()
            t_wins = t.get('windows') or []
            p_count = len(t_wins)
            found_host = ''
            found_ws_id = ''
            found_ws_name = ''
            found_cwd = ''
            is_placeholder = False
            for w in t_wins:
                uv = w.get('user_vars') or {}
                w_id_key = str(w.get('id')) if w.get('id') is not None else ''
                reg_ident = reg_panes.get(w_id_key) if w_id_key else None
                if isinstance(reg_ident, dict):
                    ident = reg_ident
                else:
                    ident = mux_remote_ctx.extract_identity_from_cmdline(w.get('cmdline') or []) or {}
                h = (ident.get('host') or ident.get('ctl_host') or '').strip()
                wid = (ident.get('ws_id') or '').strip()
                wname = (ident.get('ws_name') or '').strip()
                if wid and not wname:
                    ws_rec = reg_ws_by_key.get((h, wid))
                    if ws_rec and ws_rec.get('ws_name'):
                        wname = str(ws_rec['ws_name']).strip()
                if not wname and wid:
                    cand_wname = (uv.get('shpool_ws_name') or '').strip()
                    if cand_wname and not mux_manifest.has_control_chars(cand_wname):
                        wname = cand_wname
                if wid and mux_manifest.WS_ID_RE.fullmatch(wid) is None:
                    wid = ''
                if h and not mux_ssh_util.is_local_host(h) and not mux_ssh_util.is_valid_host(h):
                    h = ''
                rcwd = (uv.get('remote_cwd') or '').strip()
                ros = (uv.get('remote_os') or '').strip().lower()
                if h and ros and not host_os.get(h):
                    host_os[h] = ros
                if h and wid:
                    found_host = found_host or h
                    found_ws_id = found_ws_id or wid
                    found_ws_name = found_ws_name or wname or wid
                if rcwd and not found_cwd:
                    found_cwd = rcwd
                if ident.get('is_placeholder'):
                    is_placeholder = True

            if found_host and found_ws_id:
                key = (found_host, found_ws_id)
                open_ws_keys.add(key)
                grp = shpool_groups.get(key)
                if grp is None:
                    sname = shpool_state.make_kitty_session_name(found_host, found_ws_id)
                    grp = {
                        'kind': 'session',
                        'session_key': f'open:{ow_id}:{sname}',
                        'os_wid': ow_id,
                        'win_num': win_num,
                        'in_current_win': is_current,
                        'attached_here': True,
                        'snapshot_verified': snapshot_verified,
                        'is_shpool': True,
                        'host': found_host,
                        'ws_id': found_ws_id,
                        'ws_name': found_ws_name or found_ws_id,
                        'session_name': sname,
                        'color': shpool_state.get_or_assign_session_color(sname),
                        'tab_id': t_id,
                        'tabs_count': 0,
                        'panes_count': 0,
                        'is_active': False,
                        'is_focused': False,
                        'detached': is_placeholder,
                        'owner_host': '',
                        'summary': '',
                        'tabs': [],
                    }
                    shpool_groups[key] = grp
                tab_idx_in_sess = len(grp['tabs'])
                grp['tabs'].append({
                    'kind': 'tab',
                    'parent_key': grp['session_key'],
                    'attached_here': True,
                    'snapshot_verified': snapshot_verified,
                    'is_shpool': True,
                    'os_wid': ow_id,
                    'host': found_host,
                    'ws_id': found_ws_id,
                    'ws_name': grp['ws_name'],
                    'session_name': grp['session_name'],
                    'tab_id': t_id,
                    'tab_idx': tab_idx_in_sess,
                    'title': t_title or _short_cwd(found_cwd) or f'tab {tab_idx_in_sess + 1}',
                    'cwd': _short_cwd(found_cwd),
                    'panes_count': p_count,
                    'is_active': t_active,
                })
                grp['tabs_count'] += 1
                grp['panes_count'] += p_count
                if is_placeholder:
                    grp['detached'] = True
                if t_active:
                    grp['is_active'] = True
                    grp['is_focused'] = is_current
                    grp['tab_id'] = t_id
                    if is_current:
                        focused_hosts.add(found_host)
                if found_cwd and (t_active or not grp['summary']):
                    grp['summary'] = _short_cwd(found_cwd)
                elif t_title and not grp['summary']:
                    grp['summary'] = t_title
            else:
                if local_group is None:
                    local_group = {
                        'kind': 'session',
                        'session_key': f'open:{ow_id}:__local__',
                        'os_wid': ow_id,
                        'win_num': win_num,
                        'in_current_win': is_current,
                        'attached_here': True,
                        'snapshot_verified': snapshot_verified,
                        'is_shpool': False,
                        'host': 'local',
                        'ws_id': '',
                        'ws_name': 'unmanaged',
                        'session_name': '__local__',
                        'color': 'teal',
                        'tab_id': t_id,
                        'tabs_count': 0,
                        'panes_count': 0,
                        'is_active': False,
                        'is_focused': False,
                        'detached': False,
                        'owner_host': '',
                        'titles': [],
                        'summary': '',
                        'tabs': [],
                    }
                tab_idx_in_sess = len(local_group['tabs'])
                local_group['tabs'].append({
                    'kind': 'tab',
                    'parent_key': local_group['session_key'],
                    'attached_here': True,
                    'snapshot_verified': snapshot_verified,
                    'is_shpool': False,
                    'os_wid': ow_id,
                    'host': 'local',
                    'ws_id': '',
                    'ws_name': 'unmanaged',
                    'session_name': '__local__',
                    'tab_id': t_id,
                    'tab_idx': tab_idx_in_sess,
                    'title': t_title or f'tab {tab_idx_in_sess + 1}',
                    'cwd': '',
                    'panes_count': p_count,
                    'is_active': t_active,
                })
                local_group['tabs_count'] += 1
                local_group['panes_count'] += p_count
                if t_active:
                    local_group['is_active'] = True
                    local_group['is_focused'] = is_current
                    local_group['tab_id'] = t_id
                    if is_current:
                        focused_hosts.add('local')
                if t_title and t_title not in local_group['titles']:
                    local_group['titles'].append(t_title)

        for grp in shpool_groups.values():
            by_host.setdefault(grp['host'], []).append(grp)
        if local_group is not None:
            local_group['summary'] = ', '.join(local_group['titles'][:2])
            by_host.setdefault('local', []).append(local_group)

    def _add_unattached_ws(host: str, ws: dict[str, Any]) -> None:
        wid = str(ws.get('id') or '').strip()
        if not wid or (host, wid) in open_ws_keys:
            return
        wname = (ws.get('name') or wid).strip()
        sname = shpool_state.make_kitty_session_name(host, wid)
        att_panes = int(ws.get('attached_panes') or 0)
        owner_host = (ws.get('owner_host') or '').strip() if att_panes > 0 else ''
        raw_tabs = ws.get('tabs') or []
        skey = f'avail:{host}:{wid}'
        tab_rows: list[dict[str, Any]] = []
        first_cwd = ''
        for idx, rt in enumerate(raw_tabs):
            rcwd = (rt.get('cwd') or '').strip()
            scwd = _short_cwd(rcwd)
            if scwd and not first_cwd:
                first_cwd = scwd
            rtitle = (rt.get('title') or '').strip() or scwd or f'tab {idx + 1}'
            tab_rows.append({
                'kind': 'tab',
                'parent_key': skey,
                'attached_here': False,
                'is_shpool': True,
                'os_wid': None,
                'host': host,
                'ws_id': wid,
                'ws_name': wname,
                'session_name': sname,
                'tab_id': None,
                'tab_idx': int(rt.get('idx', idx)),
                'title': rtitle,
                'cwd': scwd,
                'panes_count': int(rt.get('panes_count') or 1),
                'is_active': False,
            })
        by_host.setdefault(host, []).append({
            'kind': 'session',
            'session_key': skey,
            'os_wid': None,
            'win_num': 0,
            'attached_here': False,
            'is_shpool': True,
            'host': host,
            'ws_id': wid,
            'ws_name': wname,
            'session_name': sname,
            'color': shpool_state.get_or_assign_session_color(sname),
            'tab_id': None,
            'tabs_count': int(ws.get('tabs_count') or len(tab_rows)),
            'panes_count': int(ws.get('panes_count') or 0),
            'is_active': False,
            'is_focused': False,
            'detached': not bool(owner_host),
            'owner_host': owner_host,
            'summary': first_cwd,
            'tabs': tab_rows,
        })

    # Local zmx workspaces (fast ~5ms local read, zero network)
    local_rows, local_err = shpool_mux.list_workspaces('local')
    if local_err is None:
        for ws in local_rows:
            _add_unattached_ws('local', ws)

    # Cached / passively discovered remote workspaces
    if remote_ws_by_host:
        for rhost, rrows in remote_ws_by_host.items():
            for ws in rrows:
                _add_unattached_ws(rhost, ws)

    # Order hosts: local -> focused remote hosts -> other open remote hosts -> other hosts
    def _host_sort_key(h: str) -> tuple[int, str]:
        if h == 'local':
            return (0, h)
        sess_list = by_host[h]
        has_open = any(s.get('attached_here') for s in sess_list)
        if h in focused_hosts:
            return (1, h)
        if has_open:
            return (2, h)
        return (3, h)

    groups: list[dict[str, Any]] = []
    for h in sorted(by_host.keys(), key=_host_sort_key):
        # Order sessions within a host: open/focused first, then open, then available, then unmanaged
        s_list = sorted(
            by_host[h],
            key=lambda s: (
                0 if (s.get('attached_here') and s.get('is_shpool') and s.get('is_focused')) else
                1 if (s.get('attached_here') and s.get('is_shpool')) else
                2 if (not s.get('attached_here') and s.get('is_shpool')) else
                3,
                (s.get('ws_name') or '').lower(),
            ),
        )
        groups.append({
            'host': h,
            'os_icon': _os_icon_for_host(h, host_os.get(h, '')),
            'sessions': s_list,
        })
    return (groups, None, snapshot_warning)


query_live_tree = query_host_tree


def _find_workspace(workspaces: list[dict[str, Any]], query: str) -> dict[str, Any] | None:
    q = query.strip()
    for ws in workspaces:
        if ws.get('id') == q or ws.get('name') == q:
            return ws
    low = q.lower()
    for ws in workspaces:
        if (ws.get('name') or '').lower() == low:
            return ws
    return None


# --- CLI subcommands ---

def cmd_ls(host: str) -> None:
    rows, err = shpool_mux.list_workspaces(host)
    if err is not None:
        print(f'Error listing workspaces on {host}: {err}', file=sys.stderr)
        sys.exit(1)
    if not rows:
        print(f'No workspaces on {host}.')
        return
    nw = max(len(r.get('name') or r['id']) for r in rows)
    print(f'Workspaces on {host}:')
    for r in rows:
        name = r.get('name') or r['id']
        tc = r.get('tabs_count', 0)
        pc = r.get('panes_count', 0)
        att = r.get('attached_panes', 0)
        owner = r.get('owner_host') or ''
        st = f'attached ({owner})' if att > 0 else 'detached'
        print(f'  {name:<{nw}}  [{r["id"]}]  {tc}t·{pc}p  {st}')


def cmd_kill(host: str, targets: list[str], kill_all: bool = False) -> None:
    rows, err = shpool_mux.list_workspaces(host)
    if err is not None:
        print(f'Error listing workspaces on {host}: {err}', file=sys.stderr)
        sys.exit(1)
    ws_ids: list[str] = []
    if kill_all:
        ws_ids = [r['id'] for r in rows]
    else:
        for t in targets:
            found = _find_workspace(rows, t)
            if not found:
                print(f"Workspace '{t}' not found on {host}.", file=sys.stderr)
                sys.exit(1)
            ws_ids.append(found['id'])
    if not ws_ids:
        print(f'No workspaces to kill on {host}.')
        return
    for wid in ws_ids:
        ok, msg = shpool_mux.kill_workspace(host, wid)
        if not ok:
            print(f'Failed to kill {wid}: {msg}', file=sys.stderr)
            sys.exit(1)
        print(f'{host}: {msg}')


def cmd_rename(host: str, old_ref: str, new_name: str) -> None:
    rows, err = shpool_mux.list_workspaces(host)
    if err is not None:
        print(f'Error listing workspaces on {host}: {err}', file=sys.stderr)
        sys.exit(1)
    found = _find_workspace(rows, old_ref)
    if not found:
        print(f"Workspace '{old_ref}' not found on {host}.", file=sys.stderr)
        sys.exit(1)
    ok, rerr = shpool_mux.rename_workspace(host, found['id'], new_name)
    if not ok:
        print(f'Rename failed: {rerr}', file=sys.stderr)
        sys.exit(1)
    print(f"Renamed workspace on {host}: '{found.get('name') or found['id']}' -> '{new_name}'")


def cmd_install_ctl(host: str) -> None:
    src = os.path.join(_PKG_DIR, 'kmux_ctl.py')
    skill_src = os.path.join(_PKG_DIR, 'skills', 'kmux-ctl', 'SKILL.md')
    if not os.path.isfile(src):
        print(f'kmux_ctl.py not found at {src}', file=sys.stderr)
        sys.exit(1)
    with open(src, 'rb') as f:
        ctl_data = f.read()
    skill_data = b''
    if os.path.isfile(skill_src):
        with open(skill_src, 'rb') as f:
            skill_data = f.read()

    if shpool_mux.is_local_host(host):
        dst_dir = os.path.expanduser('~/.local/bin')
        os.makedirs(dst_dir, exist_ok=True)
        dst = os.path.join(dst_dir, 'kmux-ctl')
        with open(dst, 'wb') as f:
            f.write(ctl_data)
        os.chmod(dst, 0o755)
        msg = f'Installed local kmux-ctl -> {dst}'
        if skill_data:
            sdir = os.path.expanduser('~/.agents/skills/kmux-ctl')
            os.makedirs(sdir, exist_ok=True)
            sdst = os.path.join(sdir, 'SKILL.md')
            with open(sdst, 'wb') as f:
                f.write(skill_data)
            os.chmod(sdst, 0o644)
            msg += f' + skill -> {sdst}'
        print(msg)
        return

    payload = json.dumps({
        'ctl_b64': base64.b64encode(ctl_data).decode('ascii'),
        'skill_b64': base64.b64encode(skill_data).decode('ascii') if skill_data else '',
    }).encode('utf-8')
    remote_py = (
        'import base64, json, os, sys; '
        'd = json.loads(sys.stdin.read()); '
        'bdir = os.path.expanduser("~/.local/bin"); os.makedirs(bdir, exist_ok=True); '
        'bp = os.path.join(bdir, "kmux-ctl"); '
        'open(bp + ".tmp", "wb").write(base64.b64decode(d["ctl_b64"])); '
        'os.chmod(bp + ".tmp", 0o755); os.replace(bp + ".tmp", bp); '
        'sb = d.get("skill_b64") or ""; '
        'sdir = os.path.expanduser("~/.agents/skills/kmux-ctl"); '
        '(os.makedirs(sdir, exist_ok=True), '
        'open(os.path.join(sdir, "SKILL.md.tmp"), "wb").write(base64.b64decode(sb)), '
        'os.chmod(os.path.join(sdir, "SKILL.md.tmp"), 0o644), '
        'os.replace(os.path.join(sdir, "SKILL.md.tmp"), os.path.join(sdir, "SKILL.md"))) if sb else None'
    )
    try:
        ssh_cmd = mux_ssh_util.ssh_argv(
            host,
            f'python3 -c {shlex.quote(remote_py)}',
            disable_tty=True,
            connect_timeout=10,
        )
    except ValueError as err:
        print(f'Invalid host {host!r}: {err}', file=sys.stderr)
        sys.exit(1)
    res = subprocess.run(
        ssh_cmd,
        input=payload,
        capture_output=True,
        check=False,
        timeout=15,
    )
    if res.returncode != 0:
        err = (res.stderr.decode('utf-8', errors='replace') if res.stderr else '').strip()
        print(f'Failed to install kmux-ctl on {host}: {err or res.returncode}', file=sys.stderr)
        sys.exit(1)
    extra = ' + ~/.agents/skills/kmux-ctl/SKILL.md' if skill_data else ''
    print(f'Installed kmux-ctl on {host} -> ~/.local/bin/kmux-ctl{extra}')


def cmd_status(host: str) -> None:
    if shpool_mux.is_local_host(host):
        zmx_bin = mux_zmx.find_local_zmx()
        print(f'Local zmx: {zmx_bin or "not found"}')
        cmd_ls(host)
        return
    try:
        cm_argv = mux_ssh_util.ssh_argv(host, options=('-O', 'check'))
    except ValueError as err:
        print(f'Invalid host {host!r}: {err}', file=sys.stderr)
        sys.exit(1)
    try:
        cm = subprocess.run(cm_argv, capture_output=True, text=True, timeout=4.0, check=False)
        cm_msg = (cm.stderr or cm.stdout).strip() or ('running' if cm.returncode == 0 else 'not running')
    except (subprocess.TimeoutExpired, OSError) as err:
        cm_msg = f'check failed ({err})'
    print(f'SSH ControlMaster ({host}): {cm_msg}')
    cmd_ls(host)


# --- Interactive Catppuccin Mocha TUI ---

class _TuiState:
    def __init__(
        self,
        hosts: list[HostEntry],
        initial_host: str | None,
        start_in_tree: bool = True,
    ) -> None:
        self.hosts: list[HostEntry] = hosts
        self.view: str = 'tree' if start_in_tree else ('workspaces' if initial_host else 'hosts')
        self.host: str = initial_host or ''
        self.host_idx: int = 0
        self.host_scroll: int = 0
        self.host_filter: str = ''

        self.host_groups: list[dict[str, Any]] = []
        self.group_by: str = 'host'  # 'host' | 'window'
        self.expanded_sessions: set[str] = set()
        ws_cache, os_cache = _load_remote_ws_cache()
        self.remote_ws_cache: dict[str, list[dict[str, Any]]] = ws_cache
        self.remote_os_cache: dict[str, str] = os_cache
        self.remote_syncing: bool = False
        self.tree_error: str | None = None
        self.tree_idx: int = 0
        self.tree_scroll: int = 0
        self.tree_filter: str = ''

        # Target OS window for attach/create when drilling from tree -> hosts -> workspaces
        self.attach_target: str = 'current'
        self.attach_target_label: str = ''
        self.return_to_tree: bool = start_in_tree

        self.workspaces: list[dict[str, Any]] = []
        self.ws_loading: bool = False
        self.ws_error: str | None = None
        self.ws_idx: int = 0
        self.ws_scroll: int = 0
        self.ws_filter: str = ''

        # Spotlight tab finder view (`Cmd+P`)
        self.tabs_items: list[dict[str, Any]] = []
        self.tabs_query: str = ''
        self.tabs_idx: int = 0
        self.tabs_scroll: int = 0

        # mode: 'normal' | 'filter' | 'prompt_host' | 'prompt_new' | 'prompt_rename' | 'confirm_kill' | 'pick_color' | 'move_win' | 'move_tab'
        self.mode: str = 'normal'
        self.input_buf: str = ''
        self.target_host: str = ''
        self.target_ws_id: str = ''
        self.target_ws_name: str = ''
        self.target_session_name: str = ''
        self.target_src_os_wid: int | None = None
        self.target_tab_idx: int | None = None
        self.snapshot_warning: str | None = None
        self.move_targets: list[dict[str, Any]] = []
        self.move_tab_id: int | None = None
        self.move_tab_title: str = ''
        self.move_tab_targets: list[dict[str, Any]] = []
        self.move_tab_idx: int = 0
        self.color_idx: int = 0

        self.busy_msg: str = ''
        self.toast: str = ''
        self.toast_kind: str = 'info'

        self.fetch_gen: int = 0
        self.should_exit: bool = False
        self.lock = threading.Lock()

        if initial_host:
            for idx, entry in enumerate(self.hosts):
                if entry.alias == initial_host:
                    self.host_idx = idx
                    break

    def filtered_tree(self) -> list[dict[str, Any]]:
        q = self.tree_filter.strip().lower()
        out: list[dict[str, Any]] = []
        if self.group_by == 'window':
            orders = shpool_state.load_session_orders_disk()
            by_win: dict[tuple[int, int], list[dict[str, Any]]] = {}
            win_current: dict[tuple[int, int], bool] = {}
            for grp in self.host_groups:
                for sess in grp.get('sessions') or []:
                    if not sess.get('attached_here'):
                        continue
                    wn = int(sess.get('win_num') or 0)
                    ow = sess.get('os_wid')
                    if not wn or not isinstance(ow, int):
                        continue
                    wk = (wn, ow)
                    by_win.setdefault(wk, []).append(sess)
                    if sess.get('in_current_win'):
                        win_current[wk] = True
            for wn, ow in sorted(by_win.keys()):
                saved_ord = orders.get(ow) or []
                raw_s = by_win[(wn, ow)]
                def _win_sess_key(s: dict[str, Any]) -> tuple[int, int, str]:
                    sn = s.get('session_name') or ''
                    if sn in saved_ord:
                        return (0, saved_ord.index(sn), '')
                    return (1, 0 if sn == '__local__' else 1, (s.get('ws_name') or '').lower())
                ordered_s = sorted(raw_s, key=_win_sess_key)
                matched_rows: list[dict[str, Any]] = []
                for sess in ordered_s:
                    host = sess.get('host') or ''
                    disp_host = _display_host(host)
                    skey = sess.get('session_key') or ''
                    tabs = sess.get('tabs') or []
                    sess_hay = ' '.join([
                        host, disp_host, sess.get('ws_name') or '', sess.get('ws_id') or '',
                        'unmanaged local' if not sess.get('is_shpool') else '',
                    ]).lower()
                    sess_match = (not q) or (q in sess_hay)
                    matching_tabs = [
                        t for t in tabs
                        if not q or q in f"{t.get('title', '')} {t.get('cwd', '')}".lower()
                    ]
                    if not sess_match and not matching_tabs:
                        continue
                    is_expanded = (skey in self.expanded_sessions) or (bool(q) and bool(matching_tabs) and not sess_match)
                    row_s = dict(sess)
                    row_s['_expanded'] = is_expanded
                    row_s['_expandable'] = bool(tabs)
                    row_s['_show_host'] = True
                    matched_rows.append(row_s)
                    if is_expanded:
                        matched_rows.extend(matching_tabs if (q and not sess_match) else tabs)
                if matched_rows:
                    out.append({
                        'kind': 'window_header',
                        'os_wid': ow,
                        'win_num': wn,
                        'is_current': bool(win_current.get((wn, ow))),
                    })
                    out.extend(matched_rows)
            if not q or 'other' in q or 'host' in q or not out:
                out.append({'kind': 'other_host'})
            return out

        for grp in self.host_groups:
            host = grp['host']
            disp_host = _display_host(host)
            host_match = bool(q) and (q in host.lower() or q in disp_host.lower())
            matched_rows: list[dict[str, Any]] = []
            for sess in grp.get('sessions') or []:
                skey = sess.get('session_key') or ''
                tabs = sess.get('tabs') or []
                sess_hay = ' '.join([
                    host,
                    disp_host,
                    sess.get('ws_name') or '',
                    sess.get('ws_id') or '',
                    sess.get('summary') or '',
                    sess.get('owner_host') or '',
                    'detached' if sess.get('detached') else '',
                    'unmanaged local' if not sess.get('is_shpool') else '',
                ]).lower()
                sess_match = (not q) or host_match or (q in sess_hay)
                matching_tabs = [
                    t for t in tabs
                    if not q or host_match or q in (
                        f"{t.get('title', '')} {t.get('cwd', '')}".lower()
                    )
                ]
                if not sess_match and not matching_tabs:
                    continue
                is_expanded = (skey in self.expanded_sessions) or (bool(q) and bool(matching_tabs) and not sess_match)
                row_s = dict(sess)
                row_s['_expanded'] = is_expanded
                row_s['_expandable'] = bool(tabs)
                matched_rows.append(row_s)
                if is_expanded:
                    tabs_to_show = matching_tabs if (q and not sess_match) else tabs
                    matched_rows.extend(tabs_to_show)
            if matched_rows:
                out.append({
                    'kind': 'host_header',
                    'host': host,
                    'os_icon': grp.get('os_icon') or _os_icon_for_host(host),
                    'session_count': len(grp.get('sessions') or []),
                })
                out.extend(matched_rows)
        if not q or 'other' in q or 'host' in q or not out:
            out.append({'kind': 'other_host'})
        return out

    def filtered_hosts(self) -> list[HostEntry | None]:
        q = self.host_filter.strip().lower()
        matched: list[HostEntry | None] = [
            e for e in self.hosts if not q or q in e.alias.lower() or q in e.subtitle.lower()
        ]
        matched.append(None)
        return matched

    def filtered_workspaces(self) -> list[dict[str, Any]]:
        q = self.ws_filter.strip().lower()
        if not q:
            return list(self.workspaces)
        return [
            w for w in self.workspaces
            if q in (w.get('name') or '').lower()
            or q in (w.get('id') or '').lower()
            or q in (w.get('owner_host') or '').lower()
        ]

    def filtered_tabs(self) -> list[dict[str, Any]]:
        q = self.tabs_query.strip().lower()
        if not q:
            return list(self.tabs_items)
        tokens = [tok for tok in q.split() if tok]
        if not tokens:
            return list(self.tabs_items)

        def _is_subseq(needle: str, haystack: str) -> bool:
            if not needle:
                return True
            it = iter(haystack)
            return all(ch in it for ch in needle)

        scored: list[tuple[tuple[int, int, int], dict[str, Any]]] = []
        for tab in self.tabs_items:
            label = (tab.get('label') or '').lower()
            title = (tab.get('title') or '').lower()
            ws = (tab.get('ws_name') or '').lower()
            host_d = (tab.get('host_disp') or '').lower()
            host = (tab.get('host') or '').lower()
            pin = (tab.get('pin_icon') or '').lower()
            hay = f'{label} {title} {ws} {host_d} {host} {pin}'
            best_rank = 0
            matched = True
            for tok in tokens:
                if label == tok:
                    r = 0
                elif label.startswith(tok):
                    r = 1
                elif tok in label:
                    r = 2
                elif tok in ws or tok in host_d:
                    r = 3
                elif tok in title or tok in host:
                    r = 4
                elif _is_subseq(tok, label):
                    r = 5
                elif _is_subseq(tok, hay):
                    r = 6
                else:
                    matched = False
                    break
                if r > best_rank:
                    best_rank = r
            if matched:
                scored.append((
                    (best_rank, 0 if tab.get('in_current_win') else 1, int(tab.get('seq') or 0)),
                    tab,
                ))
        scored.sort(key=lambda pair: pair[0])
        return [tab for _, tab in scored]

    def os_window_choices(self) -> list[dict[str, Any]]:
        wins_by_num: dict[int, dict[str, Any]] = {}
        for grp in self.host_groups:
            for sess in grp.get('sessions') or []:
                if not sess.get('attached_here'):
                    continue
                wn = int(sess.get('win_num') or 0)
                ow = sess.get('os_wid')
                if not wn or not isinstance(ow, int):
                    continue
                lbl = f"{_display_host(sess['host'])}:{sess['ws_name']}" if sess.get('is_shpool') else 'local'
                cur_entry = wins_by_num.get(wn)
                if cur_entry is None or sess.get('is_active'):
                    wins_by_num[wn] = {
                        'win_num': wn,
                        'os_wid': ow,
                        'label': lbl,
                        'is_current': bool(sess.get('in_current_win')),
                    }
        return [wins_by_num[k] for k in sorted(wins_by_num.keys())]

    def set_toast(self, msg: str, kind: str = 'info') -> None:
        self.toast = msg
        self.toast_kind = kind


def _fit_footer(hints: list[tuple[str, str]], max_w: int) -> str:
    sep = f' {FG_SURFACE1}·{RST} '
    sep_w = 3
    parts: list[str] = []
    used = 0
    for key, desc in hints:
        piece_w = _vis_len(key) + 1 + _vis_len(desc)
        needed = piece_w if not parts else sep_w + piece_w
        if used + needed > max_w:
            if not parts:
                parts.append(f'{FG_OVERLAY0}{_truncate_plain(f"{key} {desc}", max_w)}{RST}')
            break
        parts.append(f'{FG_LAVENDER}{BOLD}{key}{RST} {FG_OVERLAY0}{desc}{RST}')
        used += needed
    return sep.join(parts)


def _render_tabs_tui(st: _TuiState, cols: int, lines: int) -> str:
    cols = max(28, cols)
    lines = max(8, lines)
    box_w = min(74, max(28, cols - 2))
    inner_w = box_w - 2
    left_pad = ' ' * max(0, (cols - box_w) // 2)

    filtered = st.filtered_tabs()
    total = len(st.tabs_items)
    n_filt = len(filtered)
    if n_filt == 0:
        st.tabs_idx = 0
        st.tabs_scroll = 0
    else:
        st.tabs_idx = max(0, min(st.tabs_idx, n_filt - 1))

    # Top border(1) + search(1) + div(1) + body(body_h) + bot(1) + footer(1) = body_h + 5
    max_body = max(3, min(10, lines - 6))
    body_h = max(3, min(max_body, max(n_filt, 3)))
    if st.tabs_idx < st.tabs_scroll:
        st.tabs_scroll = st.tabs_idx
    elif st.tabs_idx >= st.tabs_scroll + body_h:
        st.tabs_scroll = st.tabs_idx - body_h + 1
    st.tabs_scroll = max(0, min(st.tabs_scroll, max(0, n_filt - body_h)))

    count_str = f' {n_filt}/{total} ' if st.tabs_query.strip() else f' {total} tabs '
    dashes_left = max(1, inner_w - _vis_len(count_str) - 1)
    top_border = f'{left_pad}{FG_SURFACE1}╭{"─" * dashes_left}{FG_OVERLAY0}{count_str}{FG_SURFACE1}─╮{RST}'
    div_border = f'{left_pad}{FG_SURFACE1}├{"─" * inner_w}┤{RST}'
    bot_border = f'{left_pad}{FG_SURFACE1}╰{"─" * inner_w}╯{RST}'

    prompt_prefix = f' {FG_MAUVE}{BOLD}\uf002{RST}  {FG_SUBTEXT0}goto tab:{RST} '
    q_avail = max(4, inner_w - _vis_len(prompt_prefix) - 2)
    q_disp = st.tabs_query[-q_avail:] if len(st.tabs_query) > q_avail else st.tabs_query
    search_row = _pad_box_line(f'{prompt_prefix}{FG_TEXT}{BOLD}{q_disp}{FG_MAUVE}▏{RST}', inner_w)

    body_rows: list[str] = []
    if not filtered:
        body_rows.append(_pad_box_line(f' {FG_OVERLAY0}No matching tabs{RST}', inner_w))
    else:
        visible = filtered[st.tabs_scroll : st.tabs_scroll + body_h]
        for off, tab in enumerate(visible):
            selected = (st.tabs_scroll + off) == st.tabs_idx
            bg = BG_SURFACE0 if selected else ''
            ptr = f'{bg}{FG_MAUVE}{BOLD}▸{RST}' if selected else f'{bg} '

            pin = (tab.get('pin_icon') or '').strip()
            badge = (tab.get('pin_badge') or '').strip()
            label = (tab.get('label') or '').strip()
            title = (tab.get('title') or '').strip()
            host = tab.get('host') or 'local'
            host_disp = tab.get('host_disp') or 'local'
            ws_name = tab.get('ws_name') or 'local'
            color = tab.get('color') or 'teal'
            win_num = int(tab.get('win_num') or 1)
            in_cur = bool(tab.get('in_current_win', True))
            is_active = bool(tab.get('is_active'))

            sess_fg = _COLOR_FG.get(color, FG_TEAL)
            sess_text = 'local' if host == 'local' else (f'{host_disp}:{ws_name}' if ws_name else host_disp)
            win_tag = '' if in_cur else f' [W{win_num}]'
            active_dot = '●' if is_active else ''
            right_plain = f'{sess_text}{active_dot}{win_tag}'
            right_styled = f'{bg}{sess_fg}{sess_text}{RST}'
            if active_dot:
                right_styled += f'{bg}{FG_GREEN}{active_dot}{RST}'
            if win_tag:
                right_styled += f'{bg}{FG_OVERLAY0}{win_tag}{RST}'
            right_w = _vis_len(right_plain)

            left_budget = max(8, inner_w - right_w - 5)
            prefix_icon = f'{pin} ' if pin else ''
            badge_str = f' {badge}' if badge else ''
            show_title = bool(
                title
                and title.lower() != label.lower()
                and not pin
                and title not in ('bash', 'zsh', 'fish', 'sh', 'ssh')
            )

            name_fg = f'{bg}{FG_TEXT}{BOLD}' if selected else f'{bg}{FG_TEXT}'
            icon_styled = f'{bg}{FG_LAVENDER}{prefix_icon}{RST}' if prefix_icon else ''
            badge_styled = f'{bg}{FG_YELLOW}{BOLD}{badge_str}{RST}' if badge_str else ''
            used_w = _vis_len(prefix_icon) + _vis_len(badge_str)
            rem_w = max(4, left_budget - used_w)

            if show_title and rem_w > _vis_len(label) + 5:
                lbl_t = _truncate_plain(label, rem_w)
                t_avail = rem_w - _vis_len(lbl_t) - 3
                title_t = _truncate_plain(title, t_avail) if t_avail >= 3 else ''
                if title_t:
                    left_styled = f'{icon_styled}{name_fg}{lbl_t}{RST}{bg}{FG_OVERLAY0} · {title_t}{RST}{badge_styled}'
                else:
                    left_styled = f'{icon_styled}{name_fg}{lbl_t}{RST}{badge_styled}'
            else:
                lbl_t = _truncate_plain(label, rem_w)
                left_styled = f'{icon_styled}{name_fg}{lbl_t}{RST}{badge_styled}'

            left_part = f' {ptr} {left_styled}'
            gap = max(1, inner_w - _vis_len(left_part) - right_w - 1)
            row = f'{left_part}{bg}{" " * gap}{right_styled}{bg} {RST}'
            body_rows.append(_pad_box_line(row, inner_w, bg=bg))

    while len(body_rows) < body_h:
        body_rows.append(_pad_box_line('', inner_w))

    if st.busy_msg:
        footer_line = f'{left_pad}{FG_YELLOW}{_truncate_plain(st.busy_msg, box_w)}{RST}'
    elif st.toast:
        c = FG_GREEN if st.toast_kind == 'ok' else (FG_RED if st.toast_kind == 'err' else FG_SUBTEXT0)
        footer_line = f'{left_pad}{c}{_truncate_plain(st.toast, box_w)}{RST}'
    else:
        hints = [
            ('Enter', 'jump'),
            ('↑/↓/Tab', 'select'),
            ('^U', 'clear'),
            ('^S', 'sessions'),
            ('Esc', 'close'),
        ]
        footer_line = f'{left_pad} {_fit_footer(hints, box_w - 1)}'

    total_h = 1 + 1 + 1 + len(body_rows) + 1 + 1
    top_blank = max(0, (lines - total_h) // 2)
    out: list[str] = ['\033[H\033[2J']
    out.extend(['\r\n'] * top_blank)
    out.append(top_border + '\r\n')
    out.append(f'{left_pad}{FG_SURFACE1}│{RST}{search_row}{FG_SURFACE1}│{RST}\r\n')
    out.append(div_border + '\r\n')
    for row in body_rows:
        out.append(f'{left_pad}{FG_SURFACE1}│{RST}{row}{FG_SURFACE1}│{RST}\r\n')
    out.append(bot_border + '\r\n')
    out.append(footer_line)
    return ''.join(out)


def _render_tui(st: _TuiState, cols: int, lines: int) -> str:
    if st.view == 'tabs':
        return _render_tabs_tui(st, cols, lines)
    cols = max(24, cols)
    lines = max(10, lines)
    box_w = min(76, max(24, cols - 2))
    inner_w = box_w - 2
    left_pad = ' ' * max(0, (cols - box_w) // 2)

    out: list[str] = ['\033[H\033[2J']

    pill = f'{BG_MAUVE}{FG_CRUST}{BOLD} kmux {RST}'
    target_badge = f' → {st.attach_target_label}' if st.attach_target_label else ''
    if st.view == 'tree':
        right_styled = f'{FG_YELLOW}{ICON_SYNC} syncing…{RST}' if st.remote_syncing else ''
        max_title = max(4, box_w - _vis_len(pill) - _vis_len(right_styled) - 2)
        raw_tree_t = 'Sessions · by window' if st.group_by == 'window' else 'Sessions'
        title = f'{FG_TEXT}{BOLD}{_truncate_plain(raw_tree_t, max_title)}{RST}'
    elif st.view == 'hosts':
        right_label = f'{len(st.hosts)} host{"s" if len(st.hosts) != 1 else ""}'
        right_styled = f'{FG_OVERLAY0}{right_label}{RST}'
        max_title = max(4, box_w - _vis_len(pill) - _vis_len(right_styled) - 2)
        raw_t = f'Select Host{target_badge}'
        title = f'{FG_TEXT}{BOLD}{_truncate_plain(raw_t, max_title)}{RST}'
    else:
        if st.ws_loading:
            right_styled = f'{FG_YELLOW}loading…{RST}'
        elif st.ws_error is not None:
            right_styled = f'{FG_RED}error{RST}'
        else:
            cnt = len(st.workspaces)
            right_styled = f'{FG_OVERLAY0}{cnt} workspace{"s" if cnt != 1 else ""}{RST}'
        max_title = max(4, box_w - _vis_len(pill) - _vis_len(right_styled) - 2)
        raw_t = f'{st.host}{target_badge}'
        title = f'{FG_MAUVE}{BOLD}{_truncate_plain(raw_t, max_title)}{RST}'

    hdr_left = f'{pill} {title}'
    gap = max(1, box_w - _vis_len(hdr_left) - _vis_len(right_styled))
    header_line = f'{left_pad}{hdr_left}{" " * gap}{right_styled}'

    active_filter = (
        st.tree_filter
        if st.view == 'tree'
        else (st.host_filter if st.view == 'hosts' else st.ws_filter)
    )
    show_filter = (st.mode == 'filter') or bool(active_filter)
    overhead = 6 + (1 if show_filter else 0)
    body_h = max(3, min(18, lines - overhead))

    card_rows: list[str] = []
    scroll_info = ''

    if st.view == 'tree':
        if st.tree_error:
            head = _truncate_plain(f'Failed to query Kitty windows: {st.tree_error}', inner_w - 2)
            card_rows.append(_pad_box_line(f' {FG_RED}{BOLD}{head}{RST}', inner_w))
        else:
            eff_body_h = body_h
            if st.snapshot_warning:
                warn_txt = _truncate_plain(f'⚠ {st.snapshot_warning}', inner_w - 2)
                card_rows.append(_pad_box_line(f' {FG_YELLOW}{BOLD}{warn_txt}{RST}', inner_w))
                eff_body_h = max(2, body_h - 1)
            t_items = st.filtered_tree()
            st.tree_idx = max(0, min(st.tree_idx, max(0, len(t_items) - 1)))
            if st.tree_idx < st.tree_scroll:
                st.tree_scroll = st.tree_idx
            elif st.tree_idx >= st.tree_scroll + eff_body_h:
                st.tree_scroll = st.tree_idx - eff_body_h + 1
            st.tree_scroll = max(0, min(st.tree_scroll, max(0, len(t_items) - eff_body_h)))
            visible = t_items[st.tree_scroll : st.tree_scroll + eff_body_h]
            if len(t_items) > eff_body_h:
                scroll_info = f'{st.tree_scroll + 1}-{st.tree_scroll + len(visible)}/{len(t_items)}'

            for offset, item in enumerate(visible):
                selected = (st.tree_scroll + offset) == st.tree_idx
                bg = BG_SURFACE0 if selected else ''
                pointer = f'{FG_MAUVE}{BOLD}▸{RST}' if selected else ' '
                kind = item.get('kind')
                avail = inner_w - 4

                if kind == 'window_header':
                    wn = item.get('win_num', 1)
                    cur_tag = ' (current)' if item.get('is_current') else ''
                    left_t = f'▾ {ICON_WIN} Window {wn}{cur_tag}'
                    right_t = '[K/J] reorder'
                    if avail >= _vis_len(left_t) + _vis_len(right_t) + 2:
                        mid_gap = max(2, avail - _vis_len(left_t) - _vis_len(right_t))
                        lfg = f'{FG_BLUE}{BOLD}' if selected else f'{FG_SUBTEXT0}{BOLD}'
                        rfg = f'{FG_TEAL}' if selected else FG_OVERLAY0
                        row = f' {pointer} {bg}{lfg}{left_t}{bg}{" " * mid_gap}{rfg}{right_t}{RST}'
                    else:
                        lfg = f'{FG_BLUE}{BOLD}' if selected else f'{FG_SUBTEXT0}{BOLD}'
                        row = f' {pointer} {bg}{lfg}{_truncate_plain(left_t, avail)}{RST}'
                    card_rows.append(_pad_box_line(row, inner_w, bg=bg))
                elif kind == 'host_header':
                    h_name = item.get('host', '')
                    h_disp = _display_host(h_name)
                    os_ic = item.get('os_icon') or _os_icon_for_host(h_name)
                    left_t = f'▾ {os_ic} {h_disp}' if os_ic else f'▾ {h_disp}'
                    right_t = '[n] new'
                    if avail >= _vis_len(left_t) + _vis_len(right_t) + 2:
                        mid_gap = max(2, avail - _vis_len(left_t) - _vis_len(right_t))
                        lfg = f'{FG_BLUE}{BOLD}' if selected else f'{FG_SUBTEXT0}{BOLD}'
                        rfg = f'{FG_TEAL}' if selected else FG_OVERLAY0
                        row = f' {pointer} {bg}{lfg}{left_t}{bg}{" " * mid_gap}{rfg}{right_t}{RST}'
                    else:
                        lfg = f'{FG_BLUE}{BOLD}' if selected else f'{FG_SUBTEXT0}{BOLD}'
                        row = f' {pointer} {bg}{lfg}{_truncate_plain(left_t, avail)}{RST}'
                    card_rows.append(_pad_box_line(row, inner_w, bg=bg))
                elif kind == 'other_host':
                    left_t = '+ Other host…'
                    right_t = '[H] connect'
                    if avail >= _vis_len(left_t) + _vis_len(right_t) + 2:
                        mid_gap = max(2, avail - _vis_len(left_t) - _vis_len(right_t))
                        lfg = f'{FG_TEAL}{BOLD}' if selected else FG_TEAL
                        row = f' {pointer} {bg}{lfg}{left_t}{bg}{" " * mid_gap}{FG_OVERLAY0}{right_t}{RST}'
                    else:
                        lfg = f'{FG_TEAL}{BOLD}' if selected else FG_TEAL
                        row = f' {pointer} {bg}{lfg}{_truncate_plain(left_t, avail)}{RST}'
                    card_rows.append(_pad_box_line(row, inner_w, bg=bg))
                elif kind == 'tab':
                    t_num = int(item.get('tab_idx') or 0) + 1
                    t_title = (item.get('title') or '').strip()
                    t_cwd = (item.get('cwd') or '').strip()
                    t_pc = int(item.get('panes_count') or 1)
                    t_act = bool(item.get('is_active'))
                    indent = '      '
                    inner_avail = max(10, avail - len(indent))
                    right_bits: list[str] = []
                    if t_cwd and t_cwd != t_title and inner_avail >= 30:
                        right_bits.append(_truncate_plain(t_cwd, min(20, max(8, inner_avail // 3))))
                    if t_pc > 1:
                        right_bits.append(f'{ICON_PANES} {t_pc}')
                    right_plain = '  '.join(right_bits)
                    act_mark = f' {FG_GREEN}●' if t_act else ''
                    act_w = 2 if t_act else 0
                    num_str = f'{t_num} '
                    title_max = max(6, inner_avail - len(num_str) - _vis_len(right_plain) - act_w - 2)
                    title_t = _truncate_plain(t_title, title_max)
                    mid_gap = max(2, inner_avail - len(num_str) - _vis_len(title_t) - _vis_len(right_plain) - act_w)
                    tfg = f'{FG_TEXT}{BOLD}' if (selected or t_act) else FG_SUBTEXT0
                    row = (
                        f' {pointer} {bg}{indent}{FG_OVERLAY0}{num_str}{bg}{tfg}{title_t}{bg}'
                        f'{" " * mid_gap}{FG_OVERLAY0}{right_plain}{bg}{act_mark}{RST}'
                    )
                    card_rows.append(_pad_box_line(row, inner_w, bg=bg))
                else:
                    # kind == 'session'
                    is_shpool = bool(item.get('is_shpool'))
                    attached_here = bool(item.get('attached_here'))
                    is_active = bool(item.get('is_active'))
                    is_focused = bool(item.get('is_focused'))
                    detached = bool(item.get('detached'))
                    owner_host = (item.get('owner_host') or '').strip()
                    tc = int(item.get('tabs_count') or 0)
                    pc = int(item.get('panes_count') or 0)
                    meta_cnt = f'{ICON_TABS} {tc} {ICON_PANES} {pc}'
                    exp_glyph = (
                        ('▾' if item.get('_expanded') else '▸')
                        if item.get('_expandable')
                        else ' '
                    )

                    if is_shpool:
                        ws_lbl = item.get('ws_name') or item.get('ws_id') or 'main'
                        s_label = f"{_display_host(item.get('host', ''))}:{ws_lbl}" if item.get('_show_host') else ws_lbl
                        cname = item.get('color') or 'blue'
                        scolor = _COLOR_FG.get(cname, FG_BLUE)
                        if not attached_here:
                            dot = f'{scolor}●'
                            if owner_host:
                                badge = f'{ICON_OWNER} {owner_host}'
                                badge_fg = FG_YELLOW
                            else:
                                badge = f'{ICON_DETACHED} detached'
                                badge_fg = FG_OVERLAY0
                            nfg = f'{scolor}{BOLD}' if selected else scolor
                        elif detached:
                            dot = f'{FG_YELLOW}●'
                            badge = f'{ICON_DETACHED} detached'
                            badge_fg = FG_YELLOW
                            nfg = f'{FG_YELLOW}{BOLD}' if selected else FG_YELLOW
                        elif is_active:
                            dot = f'{scolor}●'
                            badge = ''
                            badge_fg = FG_OVERLAY0
                            nfg = f'{scolor}{BOLD}'
                        else:
                            dot = f'{scolor}●'
                            badge = ''
                            badge_fg = FG_OVERLAY0
                            nfg = f'{scolor}{BOLD}' if selected else scolor
                    else:
                        s_label = 'unmanaged'
                        dot = f'{FG_TEAL}●'
                        badge = ''
                        badge_fg = FG_OVERLAY0
                        nfg = f'{FG_TEAL}{BOLD}' if (selected or is_active) else FG_TEAL

                    # Indented: "  ▸ ● label        󰓩 2  3   2"
                    indent = '  '
                    prefix_w = len(indent) + 4  # "  ▸ ● "
                    inner_avail = max(10, avail - prefix_w)
                    badge_str = f' {badge}' if badge else ''
                    right_total_w = _vis_len(meta_cnt) + _vis_len(badge_str)
                    label_max = max(8, inner_avail - right_total_w - 2)
                    label_t = _truncate_plain(s_label, label_max)
                    mid_gap = max(2, inner_avail - _vis_len(label_t) - right_total_w)
                    row = (
                        f' {pointer} {bg}{indent}{FG_OVERLAY0}{exp_glyph} {bg}{dot} {bg}{nfg}{label_t}{bg}'
                        f'{" " * mid_gap}{FG_OVERLAY0}{meta_cnt}{bg}{badge_fg}{badge_str}{RST}'
                    )
                    card_rows.append(_pad_box_line(row, inner_w, bg=bg))
    elif st.view == 'hosts':
        items = st.filtered_hosts()
        st.host_idx = max(0, min(st.host_idx, len(items) - 1))
        if st.host_idx < st.host_scroll:
            st.host_scroll = st.host_idx
        elif st.host_idx >= st.host_scroll + body_h:
            st.host_scroll = st.host_idx - body_h + 1
        st.host_scroll = max(0, min(st.host_scroll, max(0, len(items) - body_h)))
        visible = items[st.host_scroll : st.host_scroll + body_h]
        if len(items) > body_h:
            scroll_info = f'{st.host_scroll + 1}-{st.host_scroll + len(visible)}/{len(items)}'

        for offset, item in enumerate(visible):
            selected = (st.host_scroll + offset) == st.host_idx
            bg = BG_SURFACE0 if selected else ''
            pointer = f'{FG_MAUVE}{BOLD}▸{RST}' if selected else ' '
            if item is None:
                label = _truncate_plain('+ Custom host…', inner_w - 4)
                fg_c = f'{FG_TEAL}{BOLD}' if selected else FG_TEAL
                card_rows.append(_pad_box_line(f' {pointer} {bg}{fg_c}{label}{RST}', inner_w, bg=bg))
            else:
                sub = item.subtitle
                avail = inner_w - 4
                if sub and avail >= 22:
                    sub_t = _truncate_plain(sub, max(8, avail // 2))
                    alias_t = _truncate_plain(item.alias, max(6, avail - _vis_len(sub_t) - 2))
                    mid_gap = max(2, avail - _vis_len(alias_t) - _vis_len(sub_t))
                    afg = f'{FG_TEXT}{BOLD}' if selected else FG_TEXT
                    row = f' {pointer} {bg}{afg}{alias_t}{bg}{" " * mid_gap}{FG_OVERLAY0}{sub_t}{RST}'
                else:
                    afg = f'{FG_TEXT}{BOLD}' if selected else FG_TEXT
                    row = f' {pointer} {bg}{afg}{_truncate_plain(item.alias, avail)}{RST}'
                card_rows.append(_pad_box_line(row, inner_w, bg=bg))
    else:
        if st.ws_loading and not st.workspaces:
            msg = _truncate_plain(f'Connecting to {st.host}…', inner_w - 2)
            card_rows.append(_pad_box_line(f' {FG_YELLOW}○ {msg}{RST}', inner_w))
        elif st.ws_error is not None:
            head = _truncate_plain(f'Failed to list workspaces on {st.host}:', inner_w - 2)
            card_rows.append(_pad_box_line(f' {FG_RED}{BOLD}{head}{RST}', inner_w))
            for wline in _wrap_plain(st.ws_error, max(10, inner_w - 4))[: max(1, body_h - 3)]:
                card_rows.append(_pad_box_line(f'   {FG_SUBTEXT0}{wline}{RST}', inner_w))
            card_rows.append(_pad_box_line('', inner_w))
            hint = _truncate_plain('Press r to retry · R to reset SSH · Esc for hosts', inner_w - 2)
            card_rows.append(_pad_box_line(f' {FG_OVERLAY0}{hint}{RST}', inner_w))
        else:
            rows = st.filtered_workspaces()
            if not rows:
                msg = (
                    f'No workspaces match "{st.ws_filter}" (Esc to clear)'
                    if st.ws_filter
                    else 'No workspaces yet. Press n (or Enter) to create one.'
                )
                card_rows.append(_pad_box_line(f' {FG_OVERLAY0}{_truncate_plain(msg, inner_w - 2)}{RST}', inner_w))
            else:
                st.ws_idx = max(0, min(st.ws_idx, len(rows) - 1))
                if st.ws_idx < st.ws_scroll:
                    st.ws_scroll = st.ws_idx
                elif st.ws_idx >= st.ws_scroll + body_h:
                    st.ws_scroll = st.ws_idx - body_h + 1
                st.ws_scroll = max(0, min(st.ws_scroll, max(0, len(rows) - body_h)))
                visible = rows[st.ws_scroll : st.ws_scroll + body_h]
                if len(rows) > body_h:
                    scroll_info = f'{st.ws_scroll + 1}-{st.ws_scroll + len(visible)}/{len(rows)}'

                for offset, ws in enumerate(visible):
                    selected = (st.ws_scroll + offset) == st.ws_idx
                    bg = BG_SURFACE0 if selected else ''
                    pointer = f'{FG_MAUVE}{BOLD}▸{RST}' if selected else ' '
                    wname = ws.get('name') or ws['id']
                    tc = int(ws.get('tabs_count') or 0)
                    pc = int(ws.get('panes_count') or 0)
                    att = int(ws.get('attached_panes') or 0)
                    owner = (ws.get('owner_host') or '').strip()
                    if att > 0:
                        dot = f'{FG_GREEN}●'
                        st_fg = FG_GREEN
                        status_disp = f'{tc}t·{pc}p · {owner}' if owner else f'{tc}t·{pc}p · attached'
                    else:
                        dot = f'{FG_YELLOW}○'
                        st_fg = FG_YELLOW
                        status_disp = f'{tc}t·{pc}p · detached'

                    avail = inner_w - 4
                    if avail >= 26:
                        st_t = _truncate_plain(status_disp, min(28, max(10, avail // 2)))
                        name_t = _truncate_plain(wname, max(6, avail - _vis_len(st_t) - 4))
                        mid_gap = max(2, avail - _vis_len(name_t) - _vis_len(st_t) - 2)
                        nfg = f'{FG_TEXT}{BOLD}' if selected else FG_TEXT
                        row = f' {pointer} {bg}{nfg}{name_t}{bg}{" " * mid_gap}{dot} {bg}{st_fg}{st_t}{RST}'
                    else:
                        nfg = f'{FG_TEXT}{BOLD}' if selected else FG_TEXT
                        row = f' {pointer} {bg}{dot} {bg}{nfg}{_truncate_plain(wname, max(4, avail - 2))}{RST}'
                    card_rows.append(_pad_box_line(row, inner_w, bg=bg))

    actual_body = max(3, min(body_h, max(len(card_rows), 5)))
    while len(card_rows) < actual_body:
        card_rows.append(_pad_box_line('', inner_w))
    card_rows = card_rows[:actual_body]

    if scroll_info:
        top_title = f' {scroll_info} '
        dashes_left = max(1, inner_w - _vis_len(top_title) - 1)
        top_border = f'{left_pad}{FG_SURFACE1}╭{"─" * dashes_left}{FG_OVERLAY0}{top_title}{FG_SURFACE1}─╮{RST}'
    else:
        top_border = f'{left_pad}{FG_SURFACE1}╭{"─" * inner_w}╮{RST}'
    bot_border = f'{left_pad}{FG_SURFACE1}╰{"─" * inner_w}╯{RST}'

    filter_line = ''
    if show_filter:
        q_disp = _truncate_plain(active_filter, max(4, box_w - 6))
        if st.mode == 'filter':
            filter_line = f'{left_pad}{FG_BLUE}{BOLD}/{RST} {FG_TEXT}{q_disp}{FG_MAUVE}▏{RST}'
        else:
            filter_line = f'{left_pad}{FG_OVERLAY0}/ {FG_SUBTEXT0}{q_disp}{RST}'

    if st.mode == 'prompt_host':
        label = 'Host (alias or user@host): ' if box_w >= 42 else 'Host: '
        val = st.input_buf[-max(1, box_w - _vis_len(label) - 1):]
        status_line = f'{left_pad}{FG_TEAL}{BOLD}{label}{RST}{FG_TEXT}{val}{FG_MAUVE}▏{RST}'
    elif st.mode == 'prompt_new':
        if st.attach_target == 'new':
            label = 'New workspace in new window (blank=main): ' if box_w >= 54 else 'New (new win): '
        else:
            label = 'New workspace name (blank=main): ' if box_w >= 46 else 'Workspace: '
        val = st.input_buf[-max(1, box_w - _vis_len(label) - 1):]
        status_line = f'{left_pad}{FG_GREEN}{BOLD}{label}{RST}{FG_TEXT}{val}{FG_MAUVE}▏{RST}'
    elif st.mode == 'prompt_rename':
        label = 'Rename workspace: '
        val = st.input_buf[-max(1, box_w - _vis_len(label) - 1):]
        status_line = f'{left_pad}{FG_BLUE}{BOLD}{label}{RST}{FG_TEXT}{val}{FG_MAUVE}▏{RST}'
    elif st.mode == 'confirm_kill':
        msg = _truncate_plain(f"Kill workspace '{st.target_ws_name}' & all its shells? [y/N]", box_w)
        status_line = f'{left_pad}{FG_RED}{BOLD}{msg}{RST}'
    elif st.mode == 'move_win':
        parts: list[str] = []
        for winfo in st.move_targets[:9]:
            wn = winfo['win_num']
            lbl = _truncate_plain(winfo['label'], 14)
            cur_tag = '*' if winfo.get('is_current') else ''
            parts.append(f'{FG_LAVENDER}{BOLD}[{wn}]{RST} {FG_TEXT if cur_tag else FG_SUBTEXT0}{lbl}{cur_tag}{RST}')
        parts.append(f'{FG_TEAL}{BOLD}[n]{RST} {FG_TEAL}new{RST}')
        status_line = f'{left_pad}{FG_SUBTEXT0}Move to: {RST}' + '  '.join(parts)
    elif st.mode == 'move_tab':
        parts = []
        for idx, tinfo in enumerate(st.move_tab_targets[:9]):
            lbl = _truncate_plain(tinfo['label'], 16)
            if idx == st.move_tab_idx:
                parts.append(f'{BG_MAUVE}{FG_CRUST}{BOLD} [{idx + 1}] {lbl} {RST}')
            else:
                parts.append(f'{FG_LAVENDER}{BOLD}[{idx + 1}]{RST} {FG_SUBTEXT0}{lbl}{RST}')
        status_line = f'{left_pad}{FG_SUBTEXT0}Move tab to: {RST}' + '  '.join(parts)
    elif st.mode == 'pick_color':
        pool = shpool_state.SESSION_COLOR_POOL
        swatches: list[str] = []
        for idx, cname in enumerate(pool):
            fg_c = _COLOR_FG.get(cname, FG_TEXT)
            bg_c = _COLOR_BG.get(cname, BG_MAUVE)
            if idx == st.color_idx:
                swatches.append(f'{bg_c}{FG_CRUST}{BOLD} {cname} {RST}')
            else:
                swatches.append(f'{fg_c}●{RST}{FG_OVERLAY0}{cname}{RST}')
        status_line = f'{left_pad}{FG_SUBTEXT0}Color: {RST}' + ' '.join(swatches)
    elif st.busy_msg:
        status_line = f'{left_pad}{FG_YELLOW}{_truncate_plain(st.busy_msg, box_w)}{RST}'
    elif st.toast:
        c = FG_GREEN if st.toast_kind == 'ok' else (FG_RED if st.toast_kind == 'err' else FG_SUBTEXT0)
        status_line = f'{left_pad}{c}{_truncate_plain(st.toast, box_w)}{RST}'
    else:
        status_line = ''

    if st.mode == 'filter':
        hints = [('Enter', 'apply'), ('Esc', 'clear'), ('^U', 'erase')]
    elif st.mode in ('prompt_host', 'prompt_new', 'prompt_rename'):
        hints = [('Enter', 'confirm'), ('Esc', 'cancel'), ('^U', 'clear')]
    elif st.mode == 'confirm_kill':
        hints = [('y', 'kill'), ('n/Esc', 'cancel')]
    elif st.mode == 'move_win':
        hints = [('1-9', 'window'), ('n', 'new win'), ('Esc', 'cancel')]
    elif st.mode == 'move_tab':
        hints = [('1-9', 'pick'), ('←/→', 'select'), ('Enter', 'move'), ('Esc', 'cancel')]
    elif st.mode == 'pick_color':
        hints = [('←/→', 'choose'), ('Enter', 'apply'), ('Esc', 'cancel')]
    elif st.view == 'tree':
        if st.group_by == 'window':
            hints = [
                ('Enter', 'jump'),
                ('K/J', 'reorder'),
                ('Space/l', 'expand'),
                ('w', 'move'),
                ('v', 'by host'),
                ('c', 'color'),
                ('d', 'detach'),
            ]
        else:
            hints = [
                ('Enter', 'jump'),
                ('Space/l', 'expand'),
                ('m', 'move tab'),
                ('w', 'move'),
                ('v', 'by win'),
                ('c', 'color'),
                ('d', 'detach'),
                ('x', 'kill'),
            ]
    elif st.view == 'hosts':
        hints = [
            ('Enter', 'select'),
            ('c', 'custom'),
            ('/', 'filter'),
            ('R', 'reset SSH'),
            ('Esc', 'sessions' if st.return_to_tree else 'quit'),
        ]
    else:
        hints = [
            ('Enter', 'attach' if st.attach_target != 'new' else 'open'),
            ('o', 'new win'),
            ('n', 'new'),
            ('e', 'rename'),
            ('x', 'kill'),
            ('r', 'refresh'),
            ('Esc', 'hosts'),
        ]
    footer_line = f'{left_pad}{_fit_footer(hints, box_w)}'

    total_h = 1 + (1 if show_filter else 0) + 1 + len(card_rows) + 1 + 1 + 1
    top_blank = max(1, (lines - total_h) // 3)
    out.extend(['\r\n'] * top_blank)
    out.append(header_line + '\r\n')
    if show_filter:
        out.append(filter_line + '\r\n')
    out.append(top_border + '\r\n')
    for row in card_rows:
        out.append(f'{left_pad}{FG_SURFACE1}│{RST}{row}{FG_SURFACE1}│{RST}\r\n')
    out.append(bot_border + '\r\n')
    out.append(status_line + '\r\n')
    out.append(footer_line)
    return ''.join(out)


def _read_key_events(raw: bytes) -> list[str]:
    events: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        b = raw[i : i + 1]
        if b == b'\x1b':
            if i + 2 < n and raw[i + 1 : i + 2] == b'[':
                j = i + 2
                while j < n and 0x20 <= raw[j] <= 0x3F:
                    j += 1
                if j < n:
                    seq = raw[i : j + 1]
                    i = j + 1
                    events.append({
                        b'\x1b[A': 'UP', b'\x1b[B': 'DOWN', b'\x1b[C': 'RIGHT', b'\x1b[D': 'LEFT',
                        b'\x1b[H': 'HOME', b'\x1b[F': 'END', b'\x1b[1~': 'HOME', b'\x1b[4~': 'END',
                        b'\x1b[3~': 'DELETE', b'\x1b[Z': 'SHIFT_TAB',
                    }.get(seq, ''))
                    continue
            elif i + 2 < n and raw[i + 1 : i + 2] == b'O':
                seq = raw[i : i + 3]
                i += 3
                events.append({
                    b'\x1bOA': 'UP', b'\x1bOB': 'DOWN', b'\x1bOC': 'RIGHT',
                    b'\x1bOD': 'LEFT', b'\x1bOH': 'HOME', b'\x1bOF': 'END',
                }.get(seq, ''))
                continue
            events.append('ESC')
            i += 1
        elif b in (b'\r', b'\n'):
            events.append('ENTER')
            i += 1
        elif b == b'\t':
            events.append('TAB')
            i += 1
        elif b in (b'\x7f', b'\x08'):
            events.append('BACKSPACE')
            i += 1
        elif b == b'\x03':
            events.append('CTRL_C')
            i += 1
        elif b == b'\x1d':
            events.append('CLOSE')
            i += 1
        elif b == b'\x15':
            events.append('CTRL_U')
            i += 1
        elif b == b'\x17':
            events.append('CTRL_W')
            i += 1
        elif b == b'\x10':
            events.append('CTRL_P')
            i += 1
        elif b == b'\x0e':
            events.append('CTRL_N')
            i += 1
        elif b == b'\x0b':
            events.append('CTRL_K')
            i += 1
        elif b == b'\x13':
            events.append('CTRL_S')
            i += 1
        else:
            first = raw[i]
            clen = 1 if first < 0x80 else (2 if (first & 0xE0) == 0xC0 else (3 if (first & 0xF0) == 0xE0 else (4 if (first & 0xF8) == 0xF0 else 1)))
            ch = raw[i : i + clen].decode('utf-8', errors='ignore')
            i += clen
            if ch and ch.isprintable():
                events.append(f'CHAR:{ch}')
    return [e for e in events if e]


def run_tui(
    initial_host: str | None = None,
    remote_dir: str = '',
    parent_kitty_pid: int = 0,
    pid_file: str = '',
    visible_flag: str = '',
    rc_sock: str = '',
    host_file: str = '',
    tabs_file: str = '',
    registry_file: str = '',
    registry_token: str = '',
) -> None:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print('kmux: interactive TUI requires a terminal (TTY).', file=sys.stderr)
        sys.exit(2)

    if pid_file:
        with suppress(OSError):
            with open(pid_file, 'w', encoding='utf-8') as f:
                f.write(str(os.getpid()))

    if not tabs_file and host_file and '-host-' in host_file:
        tabs_file = host_file.replace('-host-', '-tabs-') + '.json'

    persistent = bool(rc_sock)
    start_in_tree = persistent or bool(visible_flag) or (not initial_host)
    st = _TuiState(discover_ssh_hosts(), initial_host, start_in_tree=start_in_tree)
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)
    wake_reload = [False]

    def notify() -> None:
        with suppress(OSError):
            os.write(wake_w, b'1')

    def _read_current_os_wid() -> int | None:
        if visible_flag and os.path.exists(visible_flag):
            with suppress(OSError):
                with open(visible_flag, encoding='utf-8') as f:
                    raw_wid = f.read().strip().split(':', 1)[0]
                if raw_wid.isdigit():
                    return int(raw_wid)
        return None

    def load_tabs_snapshot() -> list[dict[str, Any]]:
        if not tabs_file or not os.path.exists(tabs_file):
            return []
        try:
            with open(tabs_file, encoding='utf-8') as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    sync_gen = [0]

    def refresh_tree(select_active: bool = False) -> None:
        cur_wid = _read_current_os_wid()
        with st.lock:
            cache_snap = {h: list(rows) for h, rows in st.remote_ws_cache.items()}
            os_snap = dict(st.remote_os_cache)
        groups, err, snap_warn = query_host_tree(
            current_os_wid=cur_wid,
            remote_ws_by_host=cache_snap,
            remote_os_by_host=os_snap,
            registry_file=registry_file,
            registry_token=registry_token,
            parent_kitty_pid=parent_kitty_pid,
        )
        with st.lock:
            st.host_groups = groups
            st.tree_error = err
            st.snapshot_warning = snap_warn
            flat = st.filtered_tree()
            if select_active and flat:
                chosen_idx = 0
                for idx, it in enumerate(flat):
                    if it.get('kind') == 'session' and it.get('is_focused'):
                        chosen_idx = idx
                        break
                else:
                    for idx, it in enumerate(flat):
                        if it.get('kind') == 'session':
                            chosen_idx = idx
                            break
                st.tree_idx = chosen_idx
                st.tree_scroll = 0
            else:
                st.tree_idx = max(0, min(st.tree_idx, max(0, len(flat) - 1)))

    def start_remote_tree_sync() -> None:
        with st.lock:
            sync_gen[0] += 1
            gen = sync_gen[0]
            seen_h: set[str] = set()
            candidates: list[str] = []
            for grp in st.host_groups:
                h = grp.get('host') or ''
                if h and not shpool_mux.is_local_host(h) and h not in seen_h:
                    seen_h.add(h)
                    candidates.append(h)
            for entry in st.hosts:
                h = entry.alias
                if h and not shpool_mux.is_local_host(h) and h not in seen_h:
                    seen_h.add(h)
                    candidates.append(h)
            if not candidates:
                st.remote_syncing = False
                return
            st.remote_syncing = True
        notify()

        def coordinator() -> None:
            results: dict[str, tuple[list[dict[str, Any]] | None, str]] = {}
            res_lock = threading.Lock()

            def probe(host: str) -> None:
                res = _list_remote_workspaces_passive(host)
                with res_lock:
                    results[host] = res

            threads = [threading.Thread(target=probe, args=(h,), daemon=True) for h in candidates]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)

            with st.lock:
                if gen != sync_gen[0]:
                    return
                updated = False
                for h, (rows, os_id) in results.items():
                    if os_id and st.remote_os_cache.get(h) != os_id:
                        st.remote_os_cache[h] = os_id
                        updated = True
                    if rows is not None:
                        if st.remote_ws_cache.get(h) != rows:
                            st.remote_ws_cache[h] = rows
                            updated = True
                cache_to_save = {h: list(r) for h, r in st.remote_ws_cache.items()}
                os_to_save = dict(st.remote_os_cache)
                st.remote_syncing = False
            if updated:
                _save_remote_ws_cache(cache_to_save, os_to_save)
                refresh_tree(select_active=False)
            notify()

        threading.Thread(target=coordinator, daemon=True).start()

    def enter_hosts_picker(target_wid: str, target_label: str) -> None:
        with st.lock:
            st.attach_target = target_wid
            st.attach_target_label = target_label
            st.view = 'hosts'
            st.host_filter = ''
            st.mode = 'normal'
            st.toast = ''

    def start_fetch(host: str) -> None:
        with st.lock:
            st.fetch_gen += 1
            gen = st.fetch_gen
            st.ws_loading = True
            st.ws_error = None
        notify()

        def worker() -> None:
            rows, err = shpool_mux.list_workspaces(host)
            with st.lock:
                if gen != st.fetch_gen or st.view != 'workspaces' or st.host != host:
                    return
                st.ws_loading = False
                st.ws_error = err
                st.workspaces = rows if err is None else []
            notify()

        threading.Thread(target=worker, daemon=True).start()

    def start_action(
        busy_label: str,
        fn: Any,
        refresh_after: bool = False,
        host_snapshot: str = '',
        exit_on_ok: bool = False,
        refresh_tree_after: bool = False,
    ) -> None:
        with st.lock:
            st.busy_msg = busy_label
            st.toast = ''
        notify()

        def worker() -> None:
            ok, msg = fn()
            with st.lock:
                st.busy_msg = ''
                if ok and exit_on_ok:
                    st.should_exit = True
                else:
                    st.set_toast(msg, 'ok' if ok else 'err')
            if not (ok and exit_on_ok) and refresh_tree_after:
                time.sleep(0.15)
                refresh_tree(select_active=False)
                start_remote_tree_sync()
            notify()
            if not (ok and exit_on_ok) and refresh_after and host_snapshot:
                with st.lock:
                    same = (st.view == 'workspaces' and st.host == host_snapshot)
                if same:
                    start_fetch(host_snapshot)

        threading.Thread(target=worker, daemon=True).start()

    def enter_host(host: str) -> None:
        with st.lock:
            st.host = host
            st.view = 'workspaces'
            st.workspaces = []
            st.ws_error = None
            st.ws_idx = 0
            st.ws_scroll = 0
            st.ws_filter = ''
            st.mode = 'normal'
            st.toast = ''
        start_fetch(host)

    fd = sys.stdin.fileno()
    orig_termios = termios.tcgetattr(fd)
    prev_sigwinch = signal.getsignal(signal.SIGWINCH)
    prev_sigusr1 = signal.getsignal(signal.SIGUSR1)
    prev_sigterm = signal.getsignal(signal.SIGTERM)

    def on_winch(_sig: int, _frame: Any) -> None:
        notify()

    def on_usr1(_sig: int, _frame: Any) -> None:
        wake_reload[0] = True
        notify()

    def on_term(_sig: int, _frame: Any) -> None:
        raise SystemExit(0)

    def dismiss_popup(opened: bool = False) -> bool:
        """Hide persistent popup and return True if staying resident, False to exit."""
        if not persistent:
            return False
        if visible_flag:
            if opened:
                with suppress(OSError):
                    with open(visible_flag, 'w', encoding='utf-8') as f:
                        f.write('opened')
            else:
                with suppress(OSError):
                    if os.path.exists(visible_flag):
                        os.unlink(visible_flag)
        ok_hide = _send_panel_rc(rc_sock, 'resize-os-window', {'action': 'hide'}, no_response=False)
        if parent_kitty_pid > 1:
            _activate_macos_pid(parent_kitty_pid)
        return ok_hide

    def reload_for_wake() -> None:
        new_host = ''
        if host_file and os.path.exists(host_file):
            with suppress(OSError):
                with open(host_file, encoding='utf-8') as f:
                    new_host = f.read().strip()
        if new_host == '__TABS__':
            tabs_snap = load_tabs_snapshot()
            with st.lock:
                st.tabs_items = tabs_snap
                st.tabs_query = ''
                st.tabs_idx = 0
                st.tabs_scroll = 0
                st.mode = 'normal'
                st.input_buf = ''
                st.busy_msg = ''
                st.toast = ''
                st.should_exit = False
                st.view = 'tabs'
            return
        hosts_fresh = discover_ssh_hosts()
        with st.lock:
            st.hosts = hosts_fresh
            st.tree_filter = ''
            st.expanded_sessions.clear()
            st.host_filter = ''
            st.ws_filter = ''
            st.mode = 'normal'
            st.input_buf = ''
            st.busy_msg = ''
            st.toast = ''
            st.should_exit = False
            st.fetch_gen += 1
            st.view = 'tree'
            st.ws_loading = False
            st.ws_error = None
            st.attach_target = 'current'
            st.attach_target_label = ''
            if new_host:
                st.host = new_host
                for idx, entry in enumerate(hosts_fresh):
                    if entry.alias == new_host:
                        st.host_idx = idx
                        break
        refresh_tree(select_active=True)
        start_remote_tree_sync()

    try:
        signal.signal(signal.SIGWINCH, on_winch)
        signal.signal(signal.SIGUSR1, on_usr1)
        signal.signal(signal.SIGTERM, on_term)
        tty.setraw(fd)
        os.write(sys.stdout.fileno(), b'\033[?1049h\033[?25l')
        init_mode_tok = ''
        if host_file and os.path.exists(host_file):
            with suppress(OSError):
                with open(host_file, encoding='utf-8') as f:
                    init_mode_tok = f.read().strip()
        if init_mode_tok == '__TABS__':
            tabs_snap = load_tabs_snapshot()
            with st.lock:
                st.tabs_items = tabs_snap
                st.tabs_query = ''
                st.tabs_idx = 0
                st.tabs_scroll = 0
                st.view = 'tabs'
        elif start_in_tree:
            refresh_tree(select_active=True)
            start_remote_tree_sync()
        elif initial_host:
            start_fetch(initial_host)

        need_render = True
        running = True
        while running:
            if need_render:
                try:
                    sz = os.get_terminal_size()
                    cols, lines = sz.columns, sz.lines
                except OSError:
                    cols, lines = 80, 24
                with st.lock:
                    frame = _render_tui(st, cols, lines)
                with suppress(OSError):
                    os.write(sys.stdout.fileno(), frame.encode('utf-8'))
                need_render = False

            try:
                rlist, _, _ = select.select([fd, wake_r], [], [], 5.0 if persistent else None)
            except InterruptedError:
                continue
            if not rlist:
                if persistent and parent_kitty_pid > 1:
                    try:
                        os.kill(parent_kitty_pid, 0)
                    except OSError:
                        break
                continue
            if wake_r in rlist:
                with suppress(OSError):
                    while os.read(wake_r, 1024):
                        pass
                if wake_reload[0]:
                    wake_reload[0] = False
                    reload_for_wake()
                with st.lock:
                    should_close = st.should_exit
                    if should_close:
                        st.should_exit = False
                if should_close:
                    if not dismiss_popup(opened=True):
                        st.should_exit = True
                        running = False
                        break
                need_render = True
            if fd not in rlist:
                continue
            try:
                raw = os.read(fd, 64)
            except OSError:
                break
            if not raw:
                break

            for ev in _read_key_events(raw):
                if ev in ('CTRL_C', 'CLOSE'):
                    if not dismiss_popup(opened=False):
                        running = False
                    break

                if st.mode == 'filter':
                    if ev == 'ESC':
                        st.mode = 'normal'
                        if st.view == 'tree':
                            st.tree_filter = ''
                            st.tree_idx = 0
                        elif st.view == 'hosts':
                            st.host_filter = ''
                            st.host_idx = 0
                        else:
                            st.ws_filter = ''
                            st.ws_idx = 0
                    elif ev == 'ENTER':
                        st.mode = 'normal'
                    elif ev == 'BACKSPACE':
                        if st.view == 'tree':
                            st.tree_filter = st.tree_filter[:-1]
                            st.tree_idx = 0
                        elif st.view == 'hosts':
                            st.host_filter = st.host_filter[:-1]
                            st.host_idx = 0
                        else:
                            st.ws_filter = st.ws_filter[:-1]
                            st.ws_idx = 0
                    elif ev == 'CTRL_U':
                        if st.view == 'tree':
                            st.tree_filter = ''
                            st.tree_idx = 0
                        elif st.view == 'hosts':
                            st.host_filter = ''
                            st.host_idx = 0
                        else:
                            st.ws_filter = ''
                            st.ws_idx = 0
                    elif ev == 'UP':
                        if st.view == 'tree':
                            st.tree_idx = max(0, st.tree_idx - 1)
                        elif st.view == 'hosts':
                            st.host_idx = max(0, st.host_idx - 1)
                        else:
                            st.ws_idx = max(0, st.ws_idx - 1)
                    elif ev == 'DOWN':
                        if st.view == 'tree':
                            st.tree_idx = min(max(0, len(st.filtered_tree()) - 1), st.tree_idx + 1)
                        elif st.view == 'hosts':
                            st.host_idx = min(max(0, len(st.filtered_hosts()) - 1), st.host_idx + 1)
                        else:
                            st.ws_idx = min(max(0, len(st.filtered_workspaces()) - 1), st.ws_idx + 1)
                    elif ev.startswith('CHAR:'):
                        ch = ev[5:]
                        if st.view == 'tree':
                            st.tree_filter += ch
                            st.tree_idx = 0
                        elif st.view == 'hosts':
                            st.host_filter += ch
                            st.host_idx = 0
                        else:
                            st.ws_filter += ch
                            st.ws_idx = 0
                    need_render = True
                    continue

                if st.mode in ('prompt_host', 'prompt_new', 'prompt_rename'):
                    if ev == 'ESC':
                        st.mode = 'normal'
                        st.input_buf = ''
                    elif ev == 'BACKSPACE':
                        st.input_buf = st.input_buf[:-1]
                    elif ev == 'CTRL_U':
                        st.input_buf = ''
                    elif ev == 'CTRL_W':
                        st.input_buf = re.sub(r'\S+\s*$', '', st.input_buf)
                    elif ev == 'ENTER':
                        val = st.input_buf.strip()
                        mode = st.mode
                        st.mode = 'normal'
                        st.input_buf = ''
                        if mode == 'prompt_host':
                            if val:
                                enter_host(val)
                        elif mode == 'prompt_new':
                            host = st.host
                            wname = val or 'main'
                            target_wid = st.attach_target or 'current'
                            if target_wid == 'current':
                                cur_w = _read_current_os_wid()
                                if cur_w is not None:
                                    target_wid = str(cur_w)
                            start_action(
                                f"Creating workspace '{wname}' on {host}…",
                                lambda h=host, n=wname, d=remote_dir, tw=target_wid: create_workspace_in_kitty(
                                    h, n, remote_dir=d, target_os_wid=tw
                                ),
                                exit_on_ok=True,
                            )
                        elif mode == 'prompt_rename':
                            if val and st.target_ws_id:
                                host = st.target_host or st.host
                                wid = st.target_ws_id
                                in_tree = st.view == 'tree'
                                start_action(
                                    f"Renaming to '{val}'…",
                                    lambda h=host, w=wid, n=val: (lambda r: (r[0], f"Renamed to '{n}'" if r[0] else r[1]))(shpool_mux.rename_workspace(h, w, n)),
                                    refresh_after=(not in_tree),
                                    host_snapshot=host,
                                    refresh_tree_after=in_tree,
                                )
                    elif ev.startswith('CHAR:'):
                        st.input_buf += ev[5:]
                    need_render = True
                    continue

                if st.mode == 'pick_color':
                    pool = shpool_state.SESSION_COLOR_POOL
                    if ev in ('LEFT', 'CHAR:h', 'UP', 'CHAR:k'):
                        st.color_idx = (st.color_idx - 1) % len(pool)
                    elif ev in ('RIGHT', 'CHAR:l', 'DOWN', 'CHAR:j', 'CHAR:c'):
                        st.color_idx = (st.color_idx + 1) % len(pool)
                    elif ev == 'ENTER':
                        chosen = pool[st.color_idx % len(pool)]
                        sname = st.target_session_name
                        st.mode = 'normal'
                        if sname:
                            for grp in st.host_groups:
                                for sess in grp.get('sessions') or []:
                                    if sess.get('session_name') == sname:
                                        sess['color'] = chosen
                            start_action(
                                f'Setting color to {chosen}…',
                                lambda sn=sname, col=chosen: (
                                    (lambda r: (r[0], f'Color set to {col}' if r[0] else r[1]))(
                                        set_session_color_in_kitty(sn, col)
                                    )
                                ),
                            )
                    elif ev == 'ESC':
                        st.mode = 'normal'
                    need_render = True
                    continue

                if st.mode == 'move_tab':
                    targets = st.move_tab_targets
                    chosen_t: dict[str, Any] | None = None
                    if ev == 'ESC':
                        st.mode = 'normal'
                    elif ev in ('LEFT', 'CHAR:h', 'UP', 'CHAR:k') and targets:
                        st.move_tab_idx = (st.move_tab_idx - 1) % len(targets)
                    elif ev in ('RIGHT', 'CHAR:l', 'DOWN', 'CHAR:j', 'CHAR:m') and targets:
                        st.move_tab_idx = (st.move_tab_idx + 1) % len(targets)
                    elif ev == 'ENTER' and targets:
                        chosen_t = targets[st.move_tab_idx % len(targets)]
                    elif ev.startswith('CHAR:') and ev[5:] in '123456789':
                        idx_pick = int(ev[5:]) - 1
                        if 0 <= idx_pick < len(targets):
                            chosen_t = targets[idx_pick]
                        else:
                            st.mode = 'normal'
                            st.set_toast(f'Session #{idx_pick + 1} not found', 'info')
                    if chosen_t is not None and st.move_tab_id is not None:
                        st.mode = 'normal'
                        dest_ow = chosen_t['os_wid']
                        dest_sn = chosen_t['session_name']
                        dest_lbl = chosen_t['label']
                        tid = st.move_tab_id
                        start_action(
                            f'Moving tab to {dest_lbl}…',
                            lambda ow=dest_ow, sn=dest_sn, t=tid: move_tab_to_session_in_kitty(ow, sn, t),
                            exit_on_ok=True,
                        )
                    need_render = True
                    continue

                if st.mode == 'move_win':
                    if ev == 'ESC':
                        st.mode = 'normal'
                    elif ev in ('CHAR:n', 'CHAR:N'):
                        host = st.target_host
                        wid = st.target_ws_id
                        wname = st.target_ws_name
                        f_idx = st.target_tab_idx
                        src_ow = st.target_src_os_wid
                        sname = st.target_session_name
                        st.mode = 'normal'
                        if host and wid:
                            start_action(
                                f'Moving {host}:{wname} to new window…',
                                lambda h=host, w=wid, fi=f_idx, sow=src_ow, sn=sname: open_workspace_in_kitty(
                                    h, w, target_os_wid='new', focus_tab_idx=fi, force_move=True,
                                    src_os_wid=sow, session_name=sn,
                                ),
                                exit_on_ok=True,
                            )
                    elif ev.startswith('CHAR:') and ev[5:] in '123456789':
                        want_num = int(ev[5:])
                        match_w = next((w for w in st.move_targets if w['win_num'] == want_num), None)
                        st.mode = 'normal'
                        if match_w is None:
                            st.set_toast(f'Window {want_num} not found', 'info')
                        else:
                            host = st.target_host
                            wid = st.target_ws_id
                            wname = st.target_ws_name
                            f_idx = st.target_tab_idx
                            src_ow = st.target_src_os_wid
                            sname = st.target_session_name
                            dest_wid = str(match_w['os_wid'])
                            if host and wid:
                                start_action(
                                    f'Moving {host}:{wname} to Window {want_num}…',
                                    lambda h=host, w=wid, tw=dest_wid, fi=f_idx, sow=src_ow, sn=sname: open_workspace_in_kitty(
                                        h, w, target_os_wid=tw, focus_tab_idx=fi, force_move=True,
                                        src_os_wid=sow, session_name=sn,
                                    ),
                                    exit_on_ok=True,
                                )
                    need_render = True
                    continue

                if st.mode == 'confirm_kill':
                    if ev in ('CHAR:y', 'CHAR:Y'):
                        host = st.target_host or st.host
                        wid = st.target_ws_id
                        wname = st.target_ws_name
                        in_tree = st.view == 'tree'
                        st.mode = 'normal'
                        start_action(
                            f"Killing workspace '{wname}'…",
                            lambda h=host, w=wid: shpool_mux.kill_workspace(h, w),
                            refresh_after=(not in_tree),
                            host_snapshot=host,
                            refresh_tree_after=in_tree,
                        )
                    elif ev in ('CHAR:n', 'CHAR:N', 'ESC', 'ENTER'):
                        st.mode = 'normal'
                    need_render = True
                    continue

                if st.toast:
                    st.toast = ''

                if st.view == 'tabs':
                    t_rows = st.filtered_tabs()
                    if ev == 'ESC':
                        if st.tabs_query:
                            st.tabs_query = ''
                            st.tabs_idx = 0
                            st.tabs_scroll = 0
                        else:
                            if not dismiss_popup(opened=False):
                                running = False
                            break
                    elif ev in ('UP', 'SHIFT_TAB', 'CTRL_P', 'CTRL_K'):
                        if t_rows:
                            st.tabs_idx = (st.tabs_idx - 1) % len(t_rows)
                    elif ev in ('DOWN', 'TAB', 'CTRL_N'):
                        if t_rows:
                            st.tabs_idx = (st.tabs_idx + 1) % len(t_rows)
                    elif ev == 'HOME':
                        st.tabs_idx = 0
                        st.tabs_scroll = 0
                    elif ev == 'END':
                        if t_rows:
                            st.tabs_idx = len(t_rows) - 1
                    elif ev == 'BACKSPACE':
                        if st.tabs_query:
                            st.tabs_query = st.tabs_query[:-1]
                            st.tabs_idx = 0
                            st.tabs_scroll = 0
                    elif ev == 'CTRL_U':
                        if st.tabs_query:
                            st.tabs_query = ''
                            st.tabs_idx = 0
                            st.tabs_scroll = 0
                    elif ev == 'CTRL_W':
                        if st.tabs_query:
                            q2 = st.tabs_query.rstrip()
                            sp = q2.rfind(' ')
                            st.tabs_query = q2[: sp + 1] if sp >= 0 else ''
                            st.tabs_idx = 0
                            st.tabs_scroll = 0
                    elif ev == 'CTRL_S':
                        st.view = 'tree'
                        st.mode = 'normal'
                        refresh_tree(select_active=True)
                        start_remote_tree_sync()
                    elif ev == 'ENTER':
                        if t_rows and 0 <= st.tabs_idx < len(t_rows):
                            chosen = t_rows[st.tabs_idx]
                            ow_id = int(chosen.get('os_wid') or 0)
                            sname = chosen.get('session_name') or '__local__'
                            tid = chosen.get('tab_id')
                            label = chosen.get('label') or chosen.get('title') or 'tab'
                            start_action(
                                f'Jumping to {label}…',
                                lambda ow=ow_id, sn=sname, ti=tid: switch_session_in_kitty(ow, sn, tab_id=ti),
                                exit_on_ok=True,
                            )
                    elif ev.startswith('CHAR:'):
                        st.tabs_query += ev[5:]
                        st.tabs_idx = 0
                        st.tabs_scroll = 0
                    need_render = True
                    continue

                if ev == 'CHAR:q':
                    if not dismiss_popup(opened=False):
                        running = False
                    break
                if ev == 'CHAR:/':
                    st.mode = 'filter'
                    need_render = True
                    continue

                if st.view == 'tree':
                    t_items = st.filtered_tree()
                    cur_item = t_items[st.tree_idx] if (t_items and 0 <= st.tree_idx < len(t_items)) else None
                    cur_w = _read_current_os_wid()
                    cur_wid_str = str(cur_w) if cur_w is not None else 'current'
                    if ev == 'ESC':
                        if st.tree_filter:
                            st.tree_filter = ''
                            st.tree_idx = 0
                        else:
                            if not dismiss_popup(opened=False):
                                running = False
                            break
                    elif ev in ('UP', 'CHAR:k'):
                        st.tree_idx = max(0, st.tree_idx - 1)
                    elif ev in ('DOWN', 'CHAR:j'):
                        st.tree_idx = min(max(0, len(t_items) - 1), st.tree_idx + 1)
                    elif ev in ('HOME', 'CHAR:g'):
                        st.tree_idx = 0
                    elif ev in ('END', 'CHAR:G'):
                        st.tree_idx = max(0, len(t_items) - 1)
                    elif ev in ('CHAR: ', 'RIGHT', 'CHAR:l'):
                        if cur_item and cur_item.get('kind') == 'session' and cur_item.get('_expandable'):
                            skey = cur_item.get('session_key') or ''
                            if ev == 'CHAR: ':
                                if skey in st.expanded_sessions:
                                    st.expanded_sessions.discard(skey)
                                else:
                                    st.expanded_sessions.add(skey)
                            else:
                                if skey not in st.expanded_sessions:
                                    st.expanded_sessions.add(skey)
                                elif st.tree_idx + 1 < len(t_items) and t_items[st.tree_idx + 1].get('kind') == 'tab':
                                    st.tree_idx += 1
                    elif ev in ('LEFT', 'CHAR:h'):
                        if cur_item:
                            if cur_item.get('kind') == 'tab':
                                pkey = cur_item.get('parent_key') or ''
                                st.expanded_sessions.discard(pkey)
                                new_items = st.filtered_tree()
                                for idx, it in enumerate(new_items):
                                    if it.get('kind') == 'session' and it.get('session_key') == pkey:
                                        st.tree_idx = idx
                                        break
                            elif cur_item.get('kind') == 'session':
                                skey = cur_item.get('session_key') or ''
                                st.expanded_sessions.discard(skey)
                    elif ev == 'TAB':
                        if st.expanded_sessions:
                            st.expanded_sessions.clear()
                        else:
                            for grp in st.host_groups:
                                for sess in grp.get('sessions') or []:
                                    if sess.get('tabs') and sess.get('session_key'):
                                        st.expanded_sessions.add(sess['session_key'])
                    elif ev == 'CHAR:v':
                        cur_skey = cur_item.get('session_key') if cur_item else None
                        st.group_by = 'window' if st.group_by == 'host' else 'host'
                        new_items = st.filtered_tree()
                        if cur_skey:
                            for idx, it in enumerate(new_items):
                                if it.get('kind') == 'session' and it.get('session_key') == cur_skey:
                                    st.tree_idx = idx
                                    break
                            else:
                                st.tree_idx = 0
                        else:
                            st.tree_idx = 0
                        st.tree_scroll = 0
                    elif ev in ('CHAR:K', 'CHAR:J'):
                        if st.group_by != 'window':
                            st.set_toast('Press v to switch to by-window view to reorder', 'info')
                        elif cur_item and cur_item.get('kind') == 'session' and cur_item.get('attached_here'):
                            ow_id = cur_item['os_wid']
                            sname = cur_item['session_name']
                            skey = cur_item.get('session_key')
                            direction = 'up' if ev == 'CHAR:K' else 'down'
                            ok_r, err_r = reorder_session_in_kitty(ow_id, sname, direction)
                            if not ok_r:
                                st.set_toast(err_r or 'Reorder failed', 'err')
                            else:
                                new_items = st.filtered_tree()
                                for idx, it in enumerate(new_items):
                                    if it.get('kind') == 'session' and it.get('session_key') == skey:
                                        st.tree_idx = idx
                                        break
                        else:
                            st.set_toast('Select an open session to reorder', 'info')
                    elif ev == 'CHAR:r':
                        refresh_tree(select_active=False)
                        start_remote_tree_sync()
                        st.set_toast('Refreshed', 'ok')
                    elif ev in ('CHAR:H', 'CHAR:a'):
                        enter_hosts_picker(cur_wid_str, 'Current Window')
                    elif ev == 'CHAR:n':
                        if cur_item and cur_item.get('kind') in ('host_header', 'session', 'tab'):
                            st.host = cur_item['host']
                            st.attach_target = cur_wid_str
                            st.input_buf = ''
                            st.mode = 'prompt_new'
                        else:
                            enter_hosts_picker(cur_wid_str, 'Current Window')
                    elif ev == 'CHAR:N':
                        if cur_item and cur_item.get('kind') in ('host_header', 'session', 'tab'):
                            st.host = cur_item['host']
                            st.attach_target = 'new'
                            st.input_buf = ''
                            st.mode = 'prompt_new'
                        else:
                            enter_hosts_picker('new', 'New Window')
                    elif ev == 'CHAR:m':
                        if cur_item and cur_item.get('kind') == 'tab':
                            if cur_item.get('attached_here') and not cur_item.get('snapshot_verified', True):
                                st.set_toast('Registry snapshot unavailable — press r or reload Kitty', 'err')
                            elif not cur_item.get('attached_here') or not cur_item.get('tab_id'):
                                st.set_toast('Attach session first to move its tabs', 'info')
                            else:
                                src_h = cur_item['host']
                                src_ow = cur_item.get('os_wid')
                                src_sn = cur_item.get('session_name') or ''
                                targets_m: list[dict[str, Any]] = []
                                for grp in st.host_groups:
                                    if grp.get('host') != src_h:
                                        continue
                                    for sess in grp.get('sessions') or []:
                                        if not sess.get('attached_here') or not sess.get('snapshot_verified', True):
                                            continue
                                        s_ow = sess.get('os_wid')
                                        s_sn = sess.get('session_name') or ''
                                        if s_ow == src_ow and s_sn == src_sn:
                                            continue
                                        wn = int(sess.get('win_num') or 0)
                                        s_lbl = sess.get('ws_name') or ('local' if s_sn == '__local__' else s_sn)
                                        if s_ow != src_ow and wn:
                                            s_lbl = f'{s_lbl} (W{wn})'
                                        targets_m.append({
                                            'os_wid': s_ow,
                                            'session_name': s_sn,
                                            'label': s_lbl,
                                        })
                                if not targets_m:
                                    st.set_toast(f'No other open {_display_host(src_h)} session', 'info')
                                else:
                                    st.move_tab_id = int(cur_item['tab_id'])
                                    st.move_tab_title = cur_item.get('title') or 'tab'
                                    st.move_tab_targets = targets_m
                                    st.move_tab_idx = 0
                                    st.mode = 'move_tab'
                        else:
                            st.set_toast('Expand a session and select a tab to move', 'info')
                    elif ev == 'CHAR:w':
                        if cur_item and cur_item.get('kind') in ('session', 'tab'):
                            if cur_item.get('attached_here') and not cur_item.get('snapshot_verified', True):
                                st.set_toast('Registry snapshot unavailable — press r or reload Kitty', 'err')
                            elif not cur_item.get('is_shpool') or not cur_item.get('ws_id'):
                                st.set_toast('Local unmanaged tabs cannot be moved here', 'info')
                            else:
                                st.target_host = cur_item['host']
                                st.target_ws_id = cur_item['ws_id']
                                st.target_ws_name = cur_item.get('ws_name') or cur_item['ws_id']
                                st.target_src_os_wid = cur_item.get('os_wid') if cur_item.get('attached_here') else None
                                st.target_session_name = cur_item.get('session_name') or ''
                                st.target_tab_idx = cur_item.get('tab_idx') if cur_item.get('kind') == 'tab' else None
                                st.move_targets = st.os_window_choices()
                                st.mode = 'move_win'
                        else:
                            st.set_toast('Select a session to move', 'info')
                    elif ev == 'CHAR:c':
                        if cur_item and cur_item.get('kind') == 'session':
                            if not cur_item.get('is_shpool'):
                                st.set_toast('Local unmanaged tabs use teal', 'info')
                            else:
                                pool = shpool_state.SESSION_COLOR_POOL
                                cur_col = cur_item.get('color') or ''
                                st.target_session_name = cur_item['session_name']
                                st.color_idx = pool.index(cur_col) if cur_col in pool else 0
                                st.mode = 'pick_color'
                        elif cur_item and cur_item.get('kind') == 'tab':
                            st.set_toast('Select the session row to change color', 'info')
                    elif ev == 'CHAR:d':
                        if cur_item and cur_item.get('kind') == 'session':
                            if cur_item.get('attached_here') and not cur_item.get('snapshot_verified', True):
                                st.set_toast('Registry snapshot unavailable — press r or reload Kitty', 'err')
                            elif not cur_item.get('is_shpool'):
                                st.set_toast('Local unmanaged tabs cannot be detached', 'info')
                            elif not cur_item.get('attached_here'):
                                st.set_toast('Session is not attached in Kitty', 'info')
                            else:
                                ow_id = cur_item['os_wid']
                                sname = cur_item['session_name']
                                label = f"{cur_item['host']}:{cur_item['ws_name']}"
                                start_action(
                                    f'Detaching {label}…',
                                    lambda ow=ow_id, sn=sname, lb=label: (
                                        (lambda r: (r[0], f'Detached {lb}' if r[0] else r[1]))(
                                            detach_session_in_kitty(ow, sn)
                                        )
                                    ),
                                    refresh_tree_after=True,
                                )
                        elif cur_item and cur_item.get('kind') == 'tab':
                            st.set_toast('Select the session row to detach', 'info')
                    elif ev == 'CHAR:e':
                        if cur_item and cur_item.get('kind') == 'session':
                            if cur_item.get('attached_here') and not cur_item.get('snapshot_verified', True):
                                st.set_toast('Registry snapshot unavailable — press r or reload Kitty', 'err')
                            elif not cur_item.get('is_shpool'):
                                st.set_toast('Local unmanaged tabs cannot be renamed', 'info')
                            else:
                                st.target_host = cur_item['host']
                                st.target_ws_id = cur_item['ws_id']
                                st.target_ws_name = cur_item['ws_name']
                                st.input_buf = st.target_ws_name
                                st.mode = 'prompt_rename'
                        elif cur_item and cur_item.get('kind') == 'tab':
                            st.set_toast('Select the session row to rename', 'info')
                    elif ev in ('CHAR:x', 'DELETE'):
                        if cur_item and cur_item.get('kind') == 'session':
                            if cur_item.get('attached_here') and not cur_item.get('snapshot_verified', True):
                                st.set_toast('Registry snapshot unavailable — press r or reload Kitty', 'err')
                            elif not cur_item.get('is_shpool'):
                                st.set_toast('Local unmanaged tabs cannot be killed here', 'info')
                            else:
                                st.target_host = cur_item['host']
                                st.target_ws_id = cur_item['ws_id']
                                st.target_ws_name = cur_item['ws_name']
                                st.mode = 'confirm_kill'
                        elif cur_item and cur_item.get('kind') == 'tab':
                            st.set_toast('Select the session row to kill', 'info')
                    elif ev == 'ENTER':
                        if cur_item is not None:
                            kind = cur_item.get('kind')
                            if kind == 'window_header':
                                enter_hosts_picker(str(cur_item['os_wid']), f"Window {cur_item.get('win_num', 1)}")
                            elif kind == 'host_header':
                                st.attach_target = cur_wid_str
                                st.attach_target_label = ''
                                enter_host(cur_item['host'])
                            elif kind == 'other_host':
                                enter_hosts_picker(cur_wid_str, 'Current Window')
                            elif kind == 'session':
                                if cur_item.get('attached_here'):
                                    if not cur_item.get('snapshot_verified', True):
                                        st.set_toast('Registry snapshot unavailable — press r or reload Kitty', 'err')
                                    else:
                                        ow_id = cur_item['os_wid']
                                        sname = cur_item['session_name']
                                        label = (
                                            f"{_display_host(cur_item['host'])}:{cur_item['ws_name']}"
                                            if cur_item.get('is_shpool')
                                            else 'local'
                                        )
                                        start_action(
                                            f'Switching to {label}…',
                                            lambda ow=ow_id, sn=sname: switch_session_in_kitty(ow, sn),
                                            exit_on_ok=True,
                                        )
                                else:
                                    host = cur_item['host']
                                    wid = cur_item['ws_id']
                                    wname = cur_item.get('ws_name') or wid
                                    start_action(
                                        f'Attaching {host}:{wname}…',
                                        lambda h=host, w=wid, tw=cur_wid_str: open_workspace_in_kitty(
                                            h, w, target_os_wid=tw
                                        ),
                                        exit_on_ok=True,
                                    )
                            elif kind == 'tab':
                                if cur_item.get('attached_here'):
                                    if not cur_item.get('snapshot_verified', True):
                                        st.set_toast('Registry snapshot unavailable — press r or reload Kitty', 'err')
                                    else:
                                        ow_id = cur_item['os_wid']
                                        sname = cur_item['session_name']
                                        tid = cur_item.get('tab_id')
                                        label = cur_item.get('title') or cur_item.get('ws_name') or 'tab'
                                        start_action(
                                            f'Jumping to {label}…',
                                            lambda ow=ow_id, sn=sname, ti=tid: switch_session_in_kitty(ow, sn, tab_id=ti),
                                            exit_on_ok=True,
                                        )
                                else:
                                    host = cur_item['host']
                                    wid = cur_item['ws_id']
                                    wname = cur_item.get('ws_name') or wid
                                    f_idx = cur_item.get('tab_idx')
                                    start_action(
                                        f'Attaching {host}:{wname}…',
                                        lambda h=host, w=wid, tw=cur_wid_str, fi=f_idx: open_workspace_in_kitty(
                                            h, w, target_os_wid=tw, focus_tab_idx=fi
                                        ),
                                        exit_on_ok=True,
                                    )
                    need_render = True
                elif st.view == 'hosts':
                    items = st.filtered_hosts()
                    if ev == 'ESC':
                        if st.host_filter:
                            st.host_filter = ''
                            st.host_idx = 0
                        elif st.return_to_tree:
                            st.view = 'tree'
                            st.attach_target = 'current'
                            st.attach_target_label = ''
                            refresh_tree(select_active=False)
                        else:
                            if not dismiss_popup(opened=False):
                                running = False
                            break
                    elif ev in ('UP', 'CHAR:k'):
                        st.host_idx = max(0, st.host_idx - 1)
                    elif ev in ('DOWN', 'CHAR:j'):
                        st.host_idx = min(max(0, len(items) - 1), st.host_idx + 1)
                    elif ev in ('HOME', 'CHAR:g'):
                        st.host_idx = 0
                    elif ev in ('END', 'CHAR:G'):
                        st.host_idx = max(0, len(items) - 1)
                    elif ev == 'CHAR:c':
                        st.mode = 'prompt_host'
                        st.input_buf = ''
                    elif ev == 'CHAR:R':
                        if items and st.host_idx < len(items) and items[st.host_idx] is not None:
                            th = items[st.host_idx].alias
                            start_action(f'Resetting SSH ControlMaster for {th}…', lambda h=th: (True, reset_control_master(h)))
                    elif ev == 'ENTER':
                        if items and st.host_idx < len(items):
                            chosen = items[st.host_idx]
                            if chosen is None:
                                st.mode = 'prompt_host'
                                st.input_buf = ''
                            else:
                                enter_host(chosen.alias)
                    need_render = True
                else:
                    rows = st.filtered_workspaces()
                    if ev in ('ESC', 'BACKSPACE'):
                        if st.ws_filter:
                            st.ws_filter = ''
                            st.ws_idx = 0
                        else:
                            with st.lock:
                                st.fetch_gen += 1
                                st.view = 'hosts'
                                st.ws_loading = False
                                st.ws_error = None
                                st.toast = ''
                    elif ev in ('UP', 'CHAR:k'):
                        st.ws_idx = max(0, st.ws_idx - 1)
                    elif ev in ('DOWN', 'CHAR:j'):
                        st.ws_idx = min(max(0, len(rows) - 1), st.ws_idx + 1)
                    elif ev in ('HOME', 'CHAR:g'):
                        st.ws_idx = 0
                    elif ev in ('END', 'CHAR:G'):
                        st.ws_idx = max(0, len(rows) - 1)
                    elif ev == 'CHAR:r':
                        start_fetch(st.host)
                    elif ev == 'CHAR:R':
                        host = st.host
                        start_action(
                            f'Resetting SSH ControlMaster for {host}…',
                            lambda h=host: (True, reset_control_master(h)),
                            refresh_after=True,
                            host_snapshot=host,
                        )
                    elif ev == 'CHAR:n':
                        st.mode = 'prompt_new'
                        st.input_buf = ''
                    elif ev == 'CHAR:e':
                        if rows and st.ws_idx < len(rows):
                            ws = rows[st.ws_idx]
                            st.target_host = st.host
                            st.target_ws_id = ws['id']
                            st.target_ws_name = ws.get('name') or ws['id']
                            st.input_buf = st.target_ws_name
                            st.mode = 'prompt_rename'
                    elif ev in ('CHAR:x', 'DELETE'):
                        if rows and st.ws_idx < len(rows):
                            ws = rows[st.ws_idx]
                            st.target_host = st.host
                            st.target_ws_id = ws['id']
                            st.target_ws_name = ws.get('name') or ws['id']
                            st.mode = 'confirm_kill'
                    elif ev == 'CHAR:o':
                        if rows and st.ws_idx < len(rows):
                            ws = rows[st.ws_idx]
                            host = st.host
                            wid = ws['id']
                            wname = ws.get('name') or wid
                            start_action(
                                f"Opening workspace '{wname}' on {host} in new window…",
                                lambda h=host, w=wid: open_workspace_in_kitty(h, w, target_os_wid='new'),
                                exit_on_ok=True,
                            )
                    elif ev == 'ENTER':
                        if rows and st.ws_idx < len(rows):
                            ws = rows[st.ws_idx]
                            host = st.host
                            wid = ws['id']
                            wname = ws.get('name') or wid
                            target_wid = st.attach_target or 'current'
                            if target_wid == 'current':
                                cur_w = _read_current_os_wid()
                                if cur_w is not None:
                                    target_wid = str(cur_w)
                            start_action(
                                f"Switching to workspace '{wname}' on {host}…",
                                lambda h=host, w=wid, tw=target_wid: open_workspace_in_kitty(h, w, target_os_wid=tw),
                                exit_on_ok=True,
                            )
                        elif not st.ws_loading and st.ws_error is None and not st.workspaces:
                            st.mode = 'prompt_new'
                            st.input_buf = ''
                    need_render = True
    finally:
        with suppress(Exception):
            signal.signal(signal.SIGWINCH, prev_sigwinch)
        with suppress(Exception):
            signal.signal(signal.SIGUSR1, prev_sigusr1)
        with suppress(Exception):
            signal.signal(signal.SIGTERM, prev_sigterm)
        with suppress(Exception):
            termios.tcsetattr(fd, termios.TCSANOW, orig_termios)
        with suppress(OSError):
            os.write(sys.stdout.fileno(), b'\033[?25h\033[?1049l')
        for pfd in (wake_r, wake_w):
            with suppress(OSError):
                os.close(pfd)
        if pid_file:
            with suppress(OSError):
                if os.path.exists(pid_file):
                    with open(pid_file, encoding='utf-8') as f:
                        if f.read().strip() == str(os.getpid()):
                            os.unlink(pid_file)
        if visible_flag:
            if st.should_exit:
                with suppress(OSError):
                    with open(visible_flag, 'w', encoding='utf-8') as f:
                        f.write('opened')
            else:
                with suppress(OSError):
                    if os.path.exists(visible_flag):
                        os.unlink(visible_flag)
        if parent_kitty_pid > 1:
            _activate_macos_pid(parent_kitty_pid)


def main() -> None:
    parser = argparse.ArgumentParser(
        prog='kmux',
        description='Window-level local & remote workspace manager for Kitty + shpool.',
        epilog=(
            'Examples:\n'
            '  kmux                              Open interactive Workspace TUI\n'
            '  kmux local                        Open Workspace TUI for this machine (local shpool)\n'
            '  kmux local ls                     List local workspaces on this machine\n'
            '  kmux devbox                       Open Workspace TUI for devbox\n'
            '  kmux devbox ls                    List workspaces on devbox\n'
            '  kmux devbox new work              Create & open workspace "work" in new Kitty window\n'
            '  kmux devbox work                  Attach (or create) workspace "work" in new Kitty window\n'
            '  kmux devbox rename work prod      Rename workspace "work" -> "prod"\n'
            '  kmux devbox kill work|--all       Kill workspace(s) and all their remote shells\n'
            '  kmux devbox reset                 Reset SSH ControlMaster & stale sockets'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument('-d', '--dir', dest='remote_dir', default='', help='Initial remote directory when creating a workspace')
    parser.add_argument('--os-window', dest='os_window', action='store_true', help='Open workspace in a new dedicated Kitty OS window')
    parser.add_argument('--tab', dest='os_window', action='store_false', help='Open workspace in the current Kitty OS window (default)')
    parser.add_argument('--kitty-to', dest='kitty_to', default='', help=argparse.SUPPRESS)
    parser.add_argument('--parent-kitty-pid', dest='parent_kitty_pid', type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument('--pid-file', dest='pid_file', default='', help=argparse.SUPPRESS)
    parser.add_argument('--visible-flag', dest='visible_flag', default='', help=argparse.SUPPRESS)
    parser.add_argument('--rc-sock', dest='rc_sock', default='', help=argparse.SUPPRESS)
    parser.add_argument('--host-file', dest='host_file', default='', help=argparse.SUPPRESS)
    parser.add_argument('--tabs-file', dest='tabs_file', default='', help=argparse.SUPPRESS)
    parser.add_argument('--registry-file', dest='registry_file', default='', help=argparse.SUPPRESS)
    parser.add_argument('--registry-token', dest='registry_token', default='', help=argparse.SUPPRESS)
    parser.add_argument('args', nargs='*', help='[host] [workspace | ls | new [name] | attach <name> | rename <old> <new> | kill <name...|--all> | status | reset]')
    ns, unknown = parser.parse_known_args()

    global _KITTY_TO
    if ns.kitty_to:
        _KITTY_TO = ns.kitty_to

    args = list(ns.args)
    kill_flags: list[str] = []
    if unknown:
        is_kill = len(args) >= 2 and args[1] in ('kill', 'rm')
        bad = [u for u in unknown if not (is_kill and u in ('--all', '-a'))]
        if bad:
            parser.error(f'unrecognized arguments: {" ".join(bad)}')
        kill_flags = list(unknown)

    if not args:
        run_tui(
            initial_host=None,
            remote_dir=ns.remote_dir,
            parent_kitty_pid=ns.parent_kitty_pid,
            pid_file=ns.pid_file,
            visible_flag=ns.visible_flag,
            rc_sock=ns.rc_sock,
            host_file=ns.host_file,
            tabs_file=ns.tabs_file,
            registry_file=ns.registry_file,
            registry_token=ns.registry_token,
        )
        return

    first = args[0]
    if first in RESERVED_SUBCOMMANDS and first not in _known_ssh_hosts():
        print(f"kmux: host is required before '{first}' (usage: kmux <host> {first} ...)", file=sys.stderr)
        sys.exit(2)

    host = first
    rest = args[1:]
    if not rest:
        run_tui(
            initial_host=host,
            remote_dir=ns.remote_dir,
            parent_kitty_pid=ns.parent_kitty_pid,
            pid_file=ns.pid_file,
            visible_flag=ns.visible_flag,
            rc_sock=ns.rc_sock,
            host_file=ns.host_file,
            tabs_file=ns.tabs_file,
            registry_file=ns.registry_file,
            registry_token=ns.registry_token,
        )
        return

    sub = rest[0]
    sub_args = rest[1:] + kill_flags
    cli_target_wid = 'new' if ns.os_window else 'current'

    if sub in ('ls', 'list'):
        cmd_ls(host)
    elif sub == 'new':
        name = sub_args[0] if sub_args else 'main'
        ok, err = create_workspace_in_kitty(host, name, remote_dir=ns.remote_dir, target_os_wid=cli_target_wid)
        if not ok:
            print(f'kmux: {err}', file=sys.stderr)
            sys.exit(1)
    elif sub in ('attach', 'a'):
        if not sub_args:
            print(f"kmux: '{sub}' requires a workspace name or id", file=sys.stderr)
            sys.exit(2)
        rows, err = shpool_mux.list_workspaces(host)
        if err is not None:
            print(f'kmux: {err}', file=sys.stderr)
            sys.exit(1)
        found = _find_workspace(rows, sub_args[0])
        if not found:
            print(f"kmux: workspace '{sub_args[0]}' not found on {host}", file=sys.stderr)
            sys.exit(1)
        ok, oerr = open_workspace_in_kitty(host, found['id'], target_os_wid=cli_target_wid)
        if not ok:
            print(f'kmux: {oerr}', file=sys.stderr)
            sys.exit(1)
    elif sub in ('rename', 'mv'):
        if len(sub_args) < 2:
            print(f'kmux: usage: kmux {host} rename <old> <new>', file=sys.stderr)
            sys.exit(2)
        cmd_rename(host, sub_args[0], sub_args[1])
    elif sub in ('kill', 'rm'):
        kill_all = '--all' in sub_args or '-a' in sub_args
        targets = [t for t in sub_args if t not in ('--all', '-a')]
        cmd_kill(host, targets, kill_all=kill_all)
    elif sub == 'status':
        cmd_status(host)
    elif sub == 'prune':
        ok, pruned, err = shpool_mux.prune_orphan_sessions(host)
        if not ok:
            print(f'kmux: {err}', file=sys.stderr)
            sys.exit(1)
        if pruned:
            print(f'Pruned {len(pruned)} orphaned kmux zmx session(s) on {host}: {", ".join(pruned)}')
        else:
            print(f'No orphaned kmux zmx sessions on {host}.')
    elif sub == 'install-ctl':
        cmd_install_ctl(host)
    elif sub == 'reset':
        print(reset_control_master(host))
    else:
        rows, err = shpool_mux.list_workspaces(host)
        if err is not None:
            print(f'kmux: {err}', file=sys.stderr)
            sys.exit(1)
        found = _find_workspace(rows, sub)
        if found:
            ok, oerr = open_workspace_in_kitty(host, found['id'], target_os_wid=cli_target_wid)
        else:
            ok, oerr = create_workspace_in_kitty(host, sub, remote_dir=ns.remote_dir, target_os_wid=cli_target_wid)
        if not ok:
            print(f'kmux: {oerr}', file=sys.stderr)
            sys.exit(1)


if __name__ == '__main__':
    main()
