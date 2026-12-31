#!/usr/bin/env python3
"""kmux-ui — Catppuccin Mocha Workspace Manager TUI & host admin CLI for Kitty + zmx."""

from __future__ import annotations

import argparse
import base64
from contextlib import suppress
import ctypes
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.request

_PKG_DIR = os.path.dirname(os.path.realpath(__file__))
_PKG_PARENT = os.path.dirname(_PKG_DIR)
if _PKG_PARENT not in sys.path:
    sys.path.insert(0, _PKG_PARENT)

from kitty_mux import kmux_render
from kitty_mux import kmux_tree
from kitty_mux import mux as shpool_mux
from kitty_mux import panel_proto
from kitty_mux import ssh_util as mux_ssh_util
from kitty_mux import state as shpool_state
from kitty_mux import tui_term
from kitty_mux import zmx as mux_zmx

# Re-exports for backward compatibility with callers & unit tests
HostEntry = kmux_tree.HostEntry
discover_ssh_hosts = kmux_tree.discover_ssh_hosts
_known_ssh_hosts = kmux_tree.known_ssh_hosts
_display_host = kmux_tree.display_host


def _format_waking_badge(msg: str) -> str:
    m = re.search(r'\(\d+s\)', msg or '')
    return f'waking {m.group(0)}…' if m else 'waking…'
_find_workspace = kmux_tree.find_workspace
_load_remote_ws_cache = kmux_tree.load_remote_ws_cache
_save_remote_ws_cache = kmux_tree.save_remote_ws_cache
_TuiState = kmux_tree.TuiState
_render_tui = kmux_render.render_tui
_render_tabs_tui = kmux_render.render_tabs_tui

KITTEN_BIN = panel_proto.find_kitten()

RESERVED_SUBCOMMANDS = frozenset({
    'ls', 'list', 'attach', 'a', 'new', 'rename', 'mv', 'kill', 'rm', 'status', 'reset',
    'install-cli', 'install-ctl', 'install-mux', 'prune',
})

_KITTY_TO: str = ''


def query_host_tree(
    current_os_wid: int | None = None,
    remote_ws_by_host: dict[str, list[dict[str, Any]]] | None = None,
    remote_os_by_host: dict[str, str] | None = None,
    *,
    session_cwds_by_host: dict[str, dict[str, str]] | None = None,
    registry_file: str = '',
    registry_token: str = '',
    parent_kitty_pid: int = 0,
) -> tuple[list[dict[str, Any]], str | None, str | None]:
    return kmux_tree.query_host_tree(
        current_os_wid=current_os_wid,
        remote_ws_by_host=remote_ws_by_host,
        remote_os_by_host=remote_os_by_host,
        session_cwds_by_host=session_cwds_by_host,
        registry_file=registry_file,
        registry_token=registry_token,
        parent_kitty_pid=parent_kitty_pid,
        kitty_to=_KITTY_TO,
        kitten_bin=KITTEN_BIN,
    )


query_live_tree = query_host_tree


def _read_key_events(raw: bytes) -> list[str]:
    dec = tui_term.IncrementalKeyDecoder()
    events = dec.feed(raw)
    events.extend(dec.flush_pending_esc())
    return events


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
    except (OSError, subprocess.SubprocessError) as err:
        parts.append(f'ControlMaster reset failed for {host}: {err}')

    removed = mux_ssh_util.unlink_dead_cm_sockets()
    if removed:
        parts.append(f'Removed {len(removed)} stale socket(s)')
    with suppress(Exception):
        from kitty_mux import mux_bridge, mux_proto
        if mux_bridge.notify_bridge_control(mux_proto.MSG_RETRY_NOW, {'host': host, 'reset': True}):
            parts.append('Reset mux tunnel')
    return '; '.join(parts)


# --- Kitty workspace dispatch helpers ---

_OBJC_ACTIVATE_CACHE: tuple[Any, Any, Any, Any, Any] | None = None
_OBJC_ACTIVATE_INIT = False


def _get_objc_activate_handles() -> tuple[Any, Any, Any, Any, Any] | None:
    global _OBJC_ACTIVATE_CACHE, _OBJC_ACTIVATE_INIT
    if _OBJC_ACTIVATE_INIT:
        return _OBJC_ACTIVATE_CACHE
    _OBJC_ACTIVATE_INIT = True
    if sys.platform != 'darwin':
        return None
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
            _OBJC_ACTIVATE_CACHE = (cls, sel_pid, sel_act, msg_pid, msg_act)
    except Exception:
        _OBJC_ACTIVATE_CACHE = None
    return _OBJC_ACTIVATE_CACHE


def _activate_macos_pid(pid: int) -> bool:
    """Explicitly return macOS focus to parent Kitty after closing the floating popup."""
    if sys.platform != 'darwin' or pid <= 1:
        return False
    handles = _get_objc_activate_handles()
    if handles is None:
        return False
    cls, sel_pid, sel_act, msg_pid, msg_act = handles
    try:
        app = msg_pid(cls, sel_pid, int(pid))
        if app:
            return bool(msg_act(app, sel_act, 2))
    except Exception:
        pass
    return False


def _send_panel_rc(rc_sock: str, cmd: str, payload: dict[str, Any] | None = None, no_response: bool = False) -> bool:
    return panel_proto.send_panel_rc(rc_sock, cmd, payload=payload, no_response=no_response) is not None


def _direct_kitty_unix_sock(target_to: str) -> str:
    if target_to.startswith('unix:'):
        p = target_to[5:]
        if p and os.path.exists(p):
            return p
    return ''


def _kitty_action(action_args: list[str], *, timeout: float = 8.0) -> tuple[bool, str]:
    target_to = _KITTY_TO or os.environ.get('KMUX_KITTY_TO') or os.environ.get('SP_KITTY_TO', '')
    if not target_to and not os.environ.get('KITTY_WINDOW_ID'):
        return (False, 'Not running inside Kitty')
    # E-1: quote every arg so empty strings, spaces, and apostrophes round-trip.
    quoted_args = [shlex.quote(str(a)) for a in action_args]

    # Fast path: direct Unix socket RC (~0.5ms) avoids spawning a `kitten @` subprocess (~40ms).
    unix_sock = _direct_kitty_unix_sock(target_to)
    if unix_sock:
        action_str = ' '.join(['kitten', 'kitty_mux/kitten.py', *quoted_args])
        res_rc = panel_proto.send_panel_rc(
            unix_sock, 'action', {'action': action_str}, timeout=timeout
        )
        if isinstance(res_rc, dict):
            if res_rc.get('ok'):
                return (True, '')
            err_rc = str(res_rc.get('error') or 'kitty action failed').strip()
            return (False, err_rc.splitlines()[0] if err_rc else 'kitty action failed')

    cmd = [KITTEN_BIN, '@']
    if target_to:
        cmd.extend(['--to', target_to])
    cmd.extend(['action', 'kitten', 'kitty_mux/kitten.py', *quoted_args])
    pass_fds: tuple[int, ...] = ()
    listen_on = target_to or os.environ.get('KITTY_LISTEN_ON', '')
    if listen_on.startswith('fd:'):
        with suppress(ValueError):
            pass_fds = (int(listen_on.split(':', 1)[1]),)
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout, pass_fds=pass_fds)
    except (OSError, subprocess.SubprocessError) as err:
        return (False, str(err))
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
    unix_sock = _direct_kitty_unix_sock(target_to)
    if unix_sock:
        res_rc = panel_proto.send_panel_rc(unix_sock, 'ls', timeout=2.0)
        if isinstance(res_rc, dict) and res_rc.get('ok'):
            return (True, '')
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
    except (OSError, subprocess.SubprocessError) as err:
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


def attach_all_workspaces_in_kitty(
    host: str,
    ws_ids: list[str],
    target_os_wid: str = 'current',
) -> tuple[bool, str]:
    """Attach every workspace in `ws_ids` on `host` into `target_os_wid` (or rebuild detached ones in place)."""
    clean_ids: list[str] = []
    for wid in ws_ids:
        w = (wid or '').strip()
        if w and w not in clean_ids:
            clean_ids.append(w)
    if not clean_ids:
        return (False, 'No unattached sessions on host')
    ok_rc, rc_err = _check_kitty_rc()
    if not ok_rc:
        return (False, rc_err)
    target = target_os_wid or 'current'
    ok_cnt = 0
    last_err = ''
    for wid in clean_ids:
        ok_one, err_one = _kitty_action(['attach_workspace', host, wid, target])
        if ok_one:
            ok_cnt += 1
        elif err_one:
            last_err = err_one
    if ok_cnt == 0:
        return (False, last_err or 'Attach all failed')
    if ok_cnt < len(clean_ids):
        return (True, f'Attached {ok_cnt}/{len(clean_ids)} session(s) ({last_err or "partial"})')
    return (True, f'Attached {ok_cnt} session{"s" if ok_cnt != 1 else ""}')


def create_workspace_in_kitty(
    host: str,
    name: str,
    remote_dir: str = '',
    target_os_wid: str = 'current',
) -> tuple[bool, str]:
    ok_rc, rc_err = _check_kitty_rc()
    if not ok_rc:
        return (False, rc_err)
    return _kitty_action(['new_workspace', host, name or 'main', remote_dir or '', target_os_wid or 'current'])


def prepare_host_in_kitty(host: str, *, reopen_panel: bool = True) -> tuple[bool, str]:
    """Ask main Kitty process to run any registered plugin host-prep/auth hook for `host`."""
    if not host or shpool_mux.is_local_host(host):
        return (False, 'invalid host')
    ok_rc, rc_err = _check_kitty_rc()
    if not ok_rc:
        return (False, rc_err)
    return _kitty_action(['prepare_host', host, '1' if reopen_panel else '0'])


def switch_session_in_kitty(os_wid: int, session_name: str, tab_id: int | None = None) -> tuple[bool, str]:
    action_args = ['switch_session', str(os_wid), session_name]
    if tab_id is not None:
        action_args.append(str(tab_id))
    return _kitty_action(action_args)


def detach_session_in_kitty(os_wid: int, session_name: str) -> tuple[bool, str]:
    return _kitty_action(['detach_session', str(os_wid), session_name])


def reorder_session_in_kitty(os_wid: int, session_name: str, direction: str) -> tuple[bool, str]:
    return _kitty_action(['reorder_session', str(os_wid), session_name, direction])


def move_tab_to_session_in_kitty(target_os_wid: int, target_session_name: str, tab_id: int) -> tuple[bool, str]:
    return _kitty_action(['move_tab_to_session', str(target_os_wid), target_session_name, str(tab_id)])


def join_pane_to_tab_in_kitty(src_window_id: int, dst_os_wid: int, dst_tab_id: int) -> tuple[bool, str]:
    return _kitty_action(['join_pane_to_tab', str(src_window_id), str(dst_os_wid), str(dst_tab_id)])


def set_session_color_in_kitty(session_name: str, color: str) -> tuple[bool, str]:
    shpool_state.set_session_color(session_name, color)
    return _kitty_action(['set_session_color', session_name, color])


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
    skill_src = os.path.join(_PKG_DIR, 'skills', 'kmux', 'SKILL.md')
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
        # Write via temp file + atomic replace so replacing a legacy `~/.local/bin/kmux -> kmux.py` symlink never overwrites kmux.py!
        dst = os.path.join(dst_dir, 'kmux')
        tmp_dst = f'{dst}.{os.getpid()}.tmp'
        with open(tmp_dst, 'wb') as f:
            f.write(ctl_data)
        os.chmod(tmp_dst, 0o755)
        os.replace(tmp_dst, dst)

        # Remove stale legacy `kmux-ctl` binary/symlink if present
        old_ctl = os.path.join(dst_dir, 'kmux-ctl')
        if os.path.lexists(old_ctl):
            with suppress(OSError):
                os.unlink(old_ctl)

        # Ensure client-side Kitty workspace CLI symlink `~/.local/bin/kmux-ui -> kmux.py`
        ui_link = os.path.join(dst_dir, 'kmux-ui')
        tmp_ui = f'{ui_link}.{os.getpid()}.tmp'
        with suppress(OSError):
            os.unlink(tmp_ui)
        os.symlink(os.path.realpath(__file__), tmp_ui)
        os.replace(tmp_ui, ui_link)

        msg = f'Installed local kmux -> {dst} (+ kmux-ui -> kmux.py)'
        if skill_data:
            sdir = os.path.expanduser('~/.agents/skills/kmux')
            os.makedirs(sdir, exist_ok=True)
            sdst = os.path.join(sdir, 'SKILL.md')
            tmp_s = f'{sdst}.{os.getpid()}.tmp'
            with open(tmp_s, 'wb') as f:
                f.write(skill_data)
            os.chmod(tmp_s, 0o644)
            os.replace(tmp_s, sdst)
            old_sdir = os.path.expanduser('~/.agents/skills/kmux-ctl')
            if os.path.isdir(old_sdir) and os.path.realpath(old_sdir) != os.path.realpath(sdir):
                with suppress(OSError):
                    shutil.rmtree(old_sdir)
            msg += f' + skill -> {sdst}'
        print(msg)
        return

    payload = json.dumps({
        'ctl_b64': base64.b64encode(ctl_data).decode('ascii'),
        'skill_b64': base64.b64encode(skill_data).decode('ascii') if skill_data else '',
    }).encode('utf-8')
    remote_py = (
        'import base64, json, os, shutil, sys; '
        'd = json.loads(sys.stdin.read()); '
        'bdir = os.path.expanduser("~/.local/bin"); os.makedirs(bdir, exist_ok=True); '
        'bp = os.path.join(bdir, "kmux"); '
        'bt = bp + f".{os.getpid()}.tmp"; '
        'open(bt, "wb").write(base64.b64decode(d["ctl_b64"])); '
        'os.chmod(bt, 0o755); os.replace(bt, bp); '
        'cp = os.path.join(bdir, "kmux-ctl"); '
        'os.unlink(cp) if os.path.lexists(cp) else None; '
        'sb = d.get("skill_b64") or ""; '
        'sdir = os.path.expanduser("~/.agents/skills/kmux"); '
        'old_sdir = os.path.expanduser("~/.agents/skills/kmux-ctl"); '
        '(os.makedirs(sdir, exist_ok=True), '
        'open(os.path.join(sdir, "SKILL.md.tmp"), "wb").write(base64.b64decode(sb)), '
        'os.chmod(os.path.join(sdir, "SKILL.md.tmp"), 0o644), '
        'os.replace(os.path.join(sdir, "SKILL.md.tmp"), os.path.join(sdir, "SKILL.md")), '
        'shutil.rmtree(old_sdir, ignore_errors=True) if os.path.isdir(old_sdir) else None) if sb else None'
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
    try:
        res = subprocess.run(ssh_cmd, input=payload, capture_output=True, check=False, timeout=15)
    except (OSError, subprocess.SubprocessError) as err:
        print(f'Failed to install kmux on {host}: {err}', file=sys.stderr)
        sys.exit(1)
    if res.returncode != 0:
        err = (res.stderr.decode('utf-8', errors='replace') if res.stderr else '').strip()
        print(f'Failed to install kmux on {host}: {err or res.returncode}', file=sys.stderr)
        sys.exit(1)
    extra = ' + ~/.agents/skills/kmux/SKILL.md' if skill_data else ''
    print(f'Installed kmux on {host} -> ~/.local/bin/kmux{extra}')


KMUX_RELAY_GITHUB_REPO = 'kafailao0/kitty-mux'
_KMUX_RELAY_RELEASE_BASE_ENV = 'KITTY_MUX_RELAY_RELEASE_BASE_URL'
_KMUX_RELAY_MAX_BYTES = 32 * 1024 * 1024


def _kmux_relay_version(relay_dir: str) -> str:
    """Return `[package].version` from `native/kmux-relay/Cargo.toml`, or ''."""
    cargo_toml = os.path.join(relay_dir, 'Cargo.toml')
    if not os.path.isfile(cargo_toml):
        return ''
    try:
        with open(cargo_toml, encoding='utf-8') as f:
            in_pkg = False
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith('#'):
                    continue
                if line.startswith('[') and line.endswith(']'):
                    in_pkg = line == '[package]'
                    continue
                if in_pkg:
                    m = re.match(r'^version\s*=\s*"([^"]+)"', line)
                    if m:
                        return m.group(1).strip()
    except OSError:
        return ''
    return ''


def _normalize_linux_arch(machine: str) -> str:
    m = (machine or '').strip().lower()
    if m in ('x86_64', 'amd64'):
        return 'x86_64'
    if m in ('aarch64', 'arm64'):
        return 'aarch64'
    return ''


def _kmux_relay_asset_name(os_name: str, machine: str) -> str:
    if (os_name or '').strip().lower() != 'linux':
        return ''
    arch = _normalize_linux_arch(machine)
    return f'kmux-relay-linux-{arch}' if arch else ''


def _parse_sha256sums(text: str) -> dict[str, str]:
    """Parse GNU `sha256sum` / `shasum -a 256` output into `{basename: hex_digest}`."""
    sums: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith('#'):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, name = parts[0].strip().lower(), parts[1].strip()
        if len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
            continue
        if name.startswith('*'):
            name = name[1:]
        name = os.path.basename(name)
        if name:
            sums[name] = digest
    return sums


def _release_base_urls(version: str) -> list[str]:
    override = os.environ.get(_KMUX_RELAY_RELEASE_BASE_ENV, '').strip()
    if override:
        return [override.rstrip('/')]
    if version:
        return [f'https://github.com/{KMUX_RELAY_GITHUB_REPO}/releases/download/kmux-relay-v{version}']
    return [f'https://github.com/{KMUX_RELAY_GITHUB_REPO}/releases/latest/download']


def _fetch_url_bytes(url: str, *, timeout: float = 20.0, max_bytes: int = _KMUX_RELAY_MAX_BYTES) -> bytes:
    req = urllib.request.Request(url, headers={'User-Agent': 'kitty-mux'})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f'response exceeded {max_bytes} bytes')
    return data


def _probe_remote_platform(host: str) -> tuple[str, str, str]:
    """Return `(os_name, machine, err)` from `uname -s && uname -m` on `host`."""
    try:
        ssh_cmd = mux_ssh_util.ssh_argv(
            host,
            f'sh -c {shlex.quote("uname -s && uname -m")}',
            disable_tty=True,
            connect_timeout=10,
        )
    except ValueError as err:
        return ('', '', f'Invalid host {host!r}: {err}')
    try:
        res = subprocess.run(ssh_cmd, capture_output=True, text=True, check=False, timeout=15)
    except (OSError, subprocess.SubprocessError) as err:
        return ('', '', str(err))
    if res.returncode != 0:
        err = (res.stderr or res.stdout or '').strip()
        return ('', '', err or f'ssh exited {res.returncode}')
    lines = [ln.strip() for ln in (res.stdout or '').splitlines() if ln.strip()]
    if len(lines) < 2:
        return ('', '', f'unexpected uname output: {(res.stdout or "").strip()!r}')
    return (lines[0], lines[1], '')


def _download_prebuilt_kmux_relay(os_name: str, machine: str, version: str) -> tuple[bytes | None, str, str]:
    """Download and SHA-256 verify a prebuilt `kmux-relay` release binary locally.

    Returns `(binary_bytes | None, asset_name, detail_or_url)`.
    """
    asset = _kmux_relay_asset_name(os_name, machine)
    if not asset:
        return (None, '', f'no prebuilt release for {os_name or "unknown"}/{machine or "unknown"}')

    last_err = ''
    bases = _release_base_urls(version)
    for idx, base in enumerate(bases):
        sums_url = f'{base}/SHA256SUMS.txt'
        try:
            sums_raw = _fetch_url_bytes(sums_url, timeout=15.0, max_bytes=262144)
        except urllib.error.HTTPError as err:
            last_err = f'HTTP {err.code} fetching {sums_url}'
            if err.code == 404 and idx + 1 < len(bases):
                continue
            return (None, asset, last_err)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as err:
            return (None, asset, f'failed fetching {sums_url}: {err}')

        sums = _parse_sha256sums(sums_raw.decode('utf-8', errors='replace'))
        expected = sums.get(asset)
        if not expected:
            return (None, asset, f'{asset} not listed in SHA256SUMS.txt')

        bin_url = f'{base}/{asset}'
        try:
            data = _fetch_url_bytes(bin_url, timeout=30.0, max_bytes=_KMUX_RELAY_MAX_BYTES)
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, ValueError) as err:
            return (None, asset, f'failed fetching {bin_url}: {err}')
        if not data:
            return (None, asset, f'empty binary from {bin_url}')

        actual = hashlib.sha256(data).hexdigest()
        if actual != expected:
            return (
                None,
                asset,
                f'SHA-256 mismatch for {asset} (expected {expected[:12]}..., got {actual[:12]}...)',
            )
        return (data, asset, bin_url)

    return (None, asset, last_err or 'release download failed')


def _install_prebuilt_kmux_relay(host: str, binary_data: bytes) -> tuple[bool, str]:
    """Stream verified `binary_data` over SSH stdin to `~/.local/bin/kmux-relay` atomically."""
    remote_sh = (
        'set -eu; '
        'mkdir -p "$HOME/.local/bin"; '
        'tmp="$HOME/.local/bin/kmux-relay.$$.tmp"; '
        'cat > "$tmp" || { rm -f "$tmp"; exit 1; }; '
        'chmod 0755 "$tmp" || { rm -f "$tmp"; exit 1; }; '
        'mv -f "$tmp" "$HOME/.local/bin/kmux-relay" || { rm -f "$tmp"; exit 1; }; '
        '"$HOME/.local/bin/kmux-relay" version'
    )
    try:
        ssh_cmd = mux_ssh_util.ssh_argv(
            host,
            f'sh -c {shlex.quote(remote_sh)}',
            disable_tty=True,
            connect_timeout=10,
        )
    except ValueError as err:
        return (False, f'Invalid host {host!r}: {err}')
    try:
        res = subprocess.run(ssh_cmd, input=binary_data, capture_output=True, check=False, timeout=30)
    except (OSError, subprocess.SubprocessError) as err:
        return (False, str(err))
    if res.returncode != 0:
        err = (res.stderr.decode('utf-8', errors='replace') if res.stderr else '').strip()
        if not err and res.stdout:
            err = res.stdout.decode('utf-8', errors='replace').strip()
        return (False, err or f'remote install exited {res.returncode}')
    ver = (res.stdout.decode('utf-8', errors='replace') if res.stdout else '').strip()
    return (True, ver)


def _install_kmux_relay_from_source(host: str, relay_dir: str) -> None:
    src_dir = os.path.join(relay_dir, 'src')
    if not os.path.isdir(src_dir):
        print(f'kmux-relay Rust source not found at {relay_dir}', file=sys.stderr)
        sys.exit(1)
    files_b64: dict[str, str] = {}
    for rel in ('Cargo.toml', 'Cargo.lock'):
        p = os.path.join(relay_dir, rel)
        if os.path.isfile(p):
            with open(p, 'rb') as f:
                files_b64[rel] = base64.b64encode(f.read()).decode('ascii')
    for name in sorted(os.listdir(src_dir)):
        if name.endswith('.rs'):
            with open(os.path.join(src_dir, name), 'rb') as f:
                files_b64[f'src/{name}'] = base64.b64encode(f.read()).decode('ascii')
    if 'Cargo.toml' not in files_b64 or 'src/main.rs' not in files_b64:
        print(f'kmux-relay Rust source incomplete in {relay_dir}', file=sys.stderr)
        sys.exit(1)

    payload = json.dumps({'files': files_b64}).encode('utf-8')
    remote_py = (
        'import base64, json, os, shutil, subprocess, sys\n'
        'd = json.loads(sys.stdin.read())["files"]\n'
        'cands = [os.path.expanduser("~/.cargo/bin/cargo"), shutil.which("cargo") or "", "/usr/bin/cargo"]\n'
        'cargo = next((c for c in cands if c and os.path.exists(c)), "")\n'
        'assert cargo, "cargo/rustc not found on remote host (install via rustup or apt)"\n'
        'broot = os.path.expanduser("~/.cache/kitty-mux/kmux-relay-build")\n'
        'os.makedirs(os.path.join(broot, "src"), exist_ok=True)\n'
        'for rel, b64 in d.items():\n'
        ' p = os.path.join(broot, rel)\n'
        ' os.makedirs(os.path.dirname(p), exist_ok=True)\n'
        ' raw = base64.b64decode(b64)\n'
        ' if not os.path.exists(p) or open(p, "rb").read() != raw:\n'
        '  open(p, "wb").write(raw)\n'
        'env = dict(os.environ)\n'
        'cbin = os.path.dirname(cargo)\n'
        'env["PATH"] = cbin + ":" + env.get("PATH", "")\n'
        'r = subprocess.run([cargo, "build", "--release"], cwd=broot, env=env, capture_output=True, text=True)\n'
        'if r.returncode != 0:\n'
        ' sys.stderr.write(r.stderr or r.stdout); sys.exit(r.returncode)\n'
        'built = os.path.join(broot, "target", "release", "kmux-relay")\n'
        'bdir = os.path.expanduser("~/.local/bin"); os.makedirs(bdir, exist_ok=True)\n'
        'dst = os.path.join(bdir, "kmux-relay"); tmp = dst + ".tmp"\n'
        'shutil.copy2(built, tmp); os.chmod(tmp, 0o755); os.replace(tmp, dst)\n'
        'vr = subprocess.run([dst, "version"], capture_output=True, text=True)\n'
        'sys.stdout.write(vr.stdout)\n'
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
    try:
        res = subprocess.run(ssh_cmd, input=payload, capture_output=True, check=False, timeout=180)
    except (OSError, subprocess.SubprocessError) as err:
        print(f'Failed to install kmux-relay on {host}: {err}', file=sys.stderr)
        sys.exit(1)
    if res.returncode != 0:
        err = (res.stderr.decode('utf-8', errors='replace') if res.stderr else '').strip()
        print(f'Failed to build/install kmux-relay on {host}: {err or res.returncode}', file=sys.stderr)
        sys.exit(1)
    ver = (res.stdout.decode('utf-8', errors='replace') if res.stdout else '').strip()
    print(f'Installed kmux-relay (built from source) on {host} -> ~/.local/bin/kmux-relay' + (f' ({ver})' if ver else ''))


def cmd_install_mux(host: str, *, from_source: bool = False) -> None:
    if shpool_mux.is_local_host(host):
        print('Local host attaches directly to local zmx (kmux-relay is for remote SSH hosts).')
        return
    try:
        mux_ssh_util.validate_host(host)
    except ValueError as err:
        print(f'Invalid host {host!r}: {err}', file=sys.stderr)
        sys.exit(1)

    relay_dir = os.path.join(_PKG_DIR, 'native', 'kmux-relay')
    if not from_source:
        os_name, machine, probe_err = _probe_remote_platform(host)
        if probe_err:
            print(f'Failed to connect to {host}: {probe_err}', file=sys.stderr)
            sys.exit(1)
        version = _kmux_relay_version(relay_dir)
        binary_data, asset, detail = _download_prebuilt_kmux_relay(os_name, machine, version)
        if binary_data is not None:
            ok_inst, inst_msg = _install_prebuilt_kmux_relay(host, binary_data)
            if ok_inst:
                print(
                    f'Installed prebuilt kmux-relay ({asset}) on {host} -> ~/.local/bin/kmux-relay'
                    + (f' ({inst_msg})' if inst_msg else '')
                )
                return
            print(
                f'Prebuilt {asset} install failed ({inst_msg}); falling back to remote cargo build...',
                file=sys.stderr,
            )
        else:
            print(
                f'Prebuilt kmux-relay unavailable ({detail}); falling back to remote cargo build...',
                file=sys.stderr,
            )

    _install_kmux_relay_from_source(host, relay_dir)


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


# --- Interactive Catppuccin Mocha TUI Controller (P1-6 / S-3) ---

class _TuiController:
    def __init__(
        self,
        *,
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
        self.initial_host = initial_host
        self.remote_dir = remote_dir
        self.parent_kitty_pid = panel_proto.infer_parent_kitty_pid(parent_kitty_pid, pid_file, rc_sock)
        self.parent_dead = False
        self.pid_file = pid_file
        self.visible_flag = visible_flag
        self.rc_sock = rc_sock
        self.host_file = host_file
        if not tabs_file and host_file and '-host-' in host_file:
            tabs_file = host_file.replace('-host-', '-tabs-') + '.json'
        self.tabs_file = tabs_file
        self.registry_file = registry_file
        self.registry_token = registry_token

        self.persistent = bool(rc_sock)
        self.start_in_tree = self.persistent or bool(visible_flag) or (not initial_host)
        self.st = _TuiState(discover_ssh_hosts(), initial_host, start_in_tree=self.start_in_tree)
        saved_ui = kmux_tree.load_ui_state()
        self.st.expanded_sessions.update(saved_ui.get('expanded_sessions') or ())
        if saved_ui.get('group_by') in ('host', 'window'):
            self.st.group_by = saved_ui['group_by']
        self.wake = tui_term.WakePipe()
        self.decoder = tui_term.IncrementalKeyDecoder()
        self.wake_reload = False
        self.should_terminate = False
        self.running = True
        self.sync_gen = 0

    def notify(self) -> None:
        self.wake.wake()

    def _persist_ui_state(self) -> None:
        kmux_tree.save_ui_state(self.st.expanded_sessions, self.st.group_by)

    def enter_tabs_search_mode(self) -> None:
        """Switch popup directly into Cmd+F tab search mode (`goto tab:`) from current tree state."""
        st = self.st
        with st.lock:
            tabs_items = kmux_tree.build_tabs_from_host_groups(st.host_groups)
            if not tabs_items:
                tabs_items = self.load_tabs_snapshot()
            st.tabs_items = tabs_items
            st.tabs_query = ''
            st.tabs_idx = 0
            st.tabs_scroll = 0
            st.tabs_action = 'jump'
            st.join_src_wid = 0
            st.join_src_label = ''
            st.mode = 'normal'
            st.input_buf = ''
            st.toast = ''
            st.view = 'tabs'

    def _enter_tabs_mode_from_token(self, tok: str) -> bool:
        """Load `__TABS__` or `__JOIN_PANE__:<src_wid>:<label>` snapshot into `tabs` view."""
        if tok == '__TABS__':
            action = 'jump'
            src_wid = 0
            src_label = ''
        elif tok.startswith('__JOIN_PANE__:'):
            action = 'join_pane'
            rest = tok[len('__JOIN_PANE__:'):]
            parts = rest.split(':', 1)
            src_wid = int(parts[0]) if (parts and parts[0].isdigit()) else 0
            src_label = parts[1].strip() if len(parts) > 1 else ''
        else:
            return False
        tabs_snap = self.load_tabs_snapshot()
        with self.st.lock:
            self.st.action_gen += 1
            self.st.tabs_items = tabs_snap
            self.st.tabs_query = ''
            self.st.tabs_idx = 0
            self.st.tabs_scroll = 0
            self.st.tabs_action = action
            self.st.join_src_wid = src_wid
            self.st.join_src_label = src_label
            self.st.mode = 'normal'
            self.st.input_buf = ''
            self.st.busy_msg = ''
            self.st.toast = ''
            self.st.should_exit = False
            self.st.view = 'tabs'
        return True

    def _read_current_os_wid(self) -> int | None:
        if self.visible_flag and os.path.exists(self.visible_flag):
            with suppress(OSError):
                with open(self.visible_flag, encoding='utf-8') as f:
                    raw_wid = f.read().strip().split(':', 1)[0]
                if raw_wid.isdigit():
                    return int(raw_wid)
        return None

    def load_tabs_snapshot(self) -> list[dict[str, Any]]:
        if not self.tabs_file or not os.path.exists(self.tabs_file):
            return []
        try:
            with open(self.tabs_file, encoding='utf-8') as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def refresh_tree(self, select_active: bool = False) -> None:
        cur_wid = self._read_current_os_wid()
        with self.st.lock:
            self.st.prune_expired_remote_cache()
            cache_snap = {h: list(rows) for h, rows in self.st.remote_ws_cache.items()}
            os_snap = dict(self.st.remote_os_cache)
            cwds_snap = {h: dict(m) for h, m in self.st.session_cwds_cache.items()}
            prev_flat = self.st.filtered_tree() if not select_active else []
            prev_key = (
                kmux_tree.selection_key_for_item(prev_flat[self.st.tree_idx])
                if (not select_active and prev_flat and 0 <= self.st.tree_idx < len(prev_flat))
                else None
            )
            prev_idx = self.st.tree_idx
        groups, err, snap_warn = query_host_tree(
            current_os_wid=cur_wid,
            remote_ws_by_host=cache_snap,
            remote_os_by_host=os_snap,
            session_cwds_by_host=cwds_snap,
            registry_file=self.registry_file,
            registry_token=self.registry_token,
            parent_kitty_pid=self.parent_kitty_pid,
        )
        with self.st.lock:
            self.st.host_groups = groups
            self.st.tree_error = err
            self.st.snapshot_warning = snap_warn
            flat = self.st.filtered_tree()
            if select_active and flat:
                sess_idx = kmux_tree.find_active_session_idx(flat)
                chosen_idx = sess_idx
                sess_item = flat[sess_idx] if 0 <= sess_idx < len(flat) else None
                if sess_item and sess_item.get('kind') == 'session':
                    skey = str(sess_item.get('session_key') or '')
                    if skey and skey in self.st.expanded_sessions:
                        tab_idx = kmux_tree.find_active_tab_idx(flat, preferred_session_key=skey)
                        if tab_idx is not None:
                            chosen_idx = tab_idx
                self.st.tree_idx = chosen_idx
                self.st.tree_scroll = 0
            else:
                self.st.tree_idx = kmux_tree.restore_selection_idx(flat, prev_key, prev_idx)

    def start_remote_tree_sync(self) -> None:
        with self.st.lock:
            self.sync_gen += 1
            gen = self.sync_gen
            seen_h: set[str] = set()
            candidates: list[str] = []
            open_remote_hosts: list[str] = []
            has_local_open = False
            for grp in self.st.host_groups:
                h = grp.get('host') or ''
                has_open_sess = any(s.get('attached_here') for s in (grp.get('sessions') or ()))
                if shpool_mux.is_local_host(h):
                    if any(s.get('attached_here') and s.get('is_shpool') for s in (grp.get('sessions') or ())):
                        has_local_open = True
                    continue
                if h and h not in seen_h:
                    seen_h.add(h)
                    candidates.append(h)
                if h and has_open_sess and h not in open_remote_hosts:
                    open_remote_hosts.append(h)
            for entry in self.st.hosts:
                h = entry.alias
                if h and not shpool_mux.is_local_host(h) and h not in seen_h:
                    seen_h.add(h)
                    candidates.append(h)
            if not candidates and not has_local_open:
                self.st.remote_syncing = False
                return
            self.st.remote_syncing = True
        self.notify()

        def coordinator() -> None:
            ws_results: dict[str, tuple[list[dict[str, Any]] | None, str]] = {}
            cwd_results: dict[str, dict[str, str]] = {}

            def _run_ws() -> None:
                if candidates:
                    ws_results.update(kmux_tree.probe_remote_hosts_passive(candidates))

            def _run_cwds() -> None:
                if open_remote_hosts or has_local_open:
                    cwd_results.update(
                        kmux_tree.probe_all_session_cwds_passive(
                            open_remote_hosts,
                            include_local=has_local_open,
                        )
                    )

            t_ws = threading.Thread(target=_run_ws, name='kmux-remote-ws-sync', daemon=True)
            t_cwds = threading.Thread(target=_run_cwds, name='kmux-remote-cwd-sync', daemon=True)
            t_ws.start()
            t_cwds.start()
            t_ws.join(timeout=6.0)
            t_cwds.join(timeout=6.0)

            now = time.time()
            with self.st.lock:
                if gen != self.sync_gen:
                    return
                updated = False
                for h, (rows, os_id) in ws_results.items():
                    if os_id and self.st.remote_os_cache.get(h) != os_id:
                        self.st.remote_os_cache[h] = os_id
                        updated = True
                    if rows is not None:
                        self.st.remote_fetched_at[h] = now
                        if self.st.remote_ws_cache.get(h) != rows:
                            self.st.remote_ws_cache[h] = rows
                            updated = True
                for h, cwds in cwd_results.items():
                    if cwds:
                        self.st.session_cwds_fetched_at[h] = now
                        if self.st.session_cwds_cache.get(h) != cwds:
                            self.st.session_cwds_cache[h] = cwds
                            updated = True
                if self.st.prune_expired_remote_cache(now=now):
                    updated = True
                cache_to_save = {h: list(r) for h, r in self.st.remote_ws_cache.items()}
                os_to_save = dict(self.st.remote_os_cache)
                ts_to_save = dict(self.st.remote_fetched_at)
                cwds_to_save = {h: dict(m) for h, m in self.st.session_cwds_cache.items()}
                cwds_ts_to_save = dict(self.st.session_cwds_fetched_at)
                self.st.remote_syncing = False
            if updated:
                kmux_tree.save_remote_ws_cache(
                    cache_to_save,
                    os_to_save,
                    ts_to_save,
                    session_cwds_by_host=cwds_to_save,
                    cwds_fetched_at_by_host=cwds_ts_to_save,
                )
                self.refresh_tree(select_active=False)
            self.notify()

        threading.Thread(target=coordinator, name='kmux-remote-sync', daemon=True).start()

    def enter_hosts_picker(self, target_wid: str, target_label: str) -> None:
        with self.st.lock:
            self.st.attach_target = target_wid
            self.st.attach_target_label = target_label
            self.st.view = 'hosts'
            self.st.host_filter = ''
            self.st.mode = 'normal'
            self.st.toast = ''

    def start_fetch(self, host: str, *, wake: bool = False, force_wake: bool = False) -> None:
        with self.st.lock:
            self.st.fetch_gen += 1
            gen = self.st.fetch_gen
            self.st.ws_loading = True
            self.st.ws_error = None
            if force_wake:
                self.st.busy_msg = f'Waking {_display_host(host)} via Wake-on-LAN…'
        self.notify()

        def worker() -> None:
            rows: list[dict[str, Any]] = []
            err: str | None = None
            should_wake = (
                (wake or force_wake)
                and bool(host)
                and not shpool_mux.is_local_host(host)
                and (force_wake or self.st.host_can_wake(host))
            )
            if should_wake:
                def _on_wol_status(state: str, msg: str) -> None:
                    with self.st.lock:
                        if gen != self.st.fetch_gen or self.st.view != 'workspaces' or self.st.host != host:
                            return
                        if state == 'waking':
                            self.st.busy_msg = msg or f'Waking {_display_host(host)} via Wake-on-LAN…'
                        elif state == 'ok':
                            self.st.busy_msg = ''
                            if msg:
                                self.st.set_toast(msg, 'info')
                        else:
                            self.st.busy_msg = ''
                    self.notify()

                attempted, awake_ok, wake_msg = shpool_mux.wake_host_interactive(
                    host,
                    force=force_wake,
                    on_status=_on_wol_status,
                )
                with self.st.lock:
                    if gen == self.st.fetch_gen and self.st.view == 'workspaces' and self.st.host == host:
                        self.st.busy_msg = ''
                if attempted and not awake_ok:
                    err = wake_msg or f'{_display_host(host)}: Wake-on-LAN timed out'

            if err is None:
                try:
                    rows, err = shpool_mux.list_workspaces(host)
                except Exception as exc:
                    rows, err = ([], str(exc))
            cache_payload: tuple[
                dict[str, list[dict[str, Any]]],
                dict[str, str],
                dict[str, float],
                dict[str, dict[str, str]],
                dict[str, float],
            ] | None = None
            with self.st.lock:
                if err is None and host and not shpool_mux.is_local_host(host):
                    self.st.remote_ws_cache[host] = list(rows)
                    self.st.remote_fetched_at[host] = time.time()
                    cache_payload = (
                        {h: list(r) for h, r in self.st.remote_ws_cache.items()},
                        dict(self.st.remote_os_cache),
                        dict(self.st.remote_fetched_at),
                        {h: dict(m) for h, m in self.st.session_cwds_cache.items()},
                        dict(self.st.session_cwds_fetched_at),
                    )
                if gen != self.st.fetch_gen or self.st.view != 'workspaces' or self.st.host != host:
                    if cache_payload is not None:
                        kmux_tree.save_remote_ws_cache(
                            cache_payload[0],
                            cache_payload[1],
                            cache_payload[2],
                            session_cwds_by_host=cache_payload[3],
                            cwds_fetched_at_by_host=cache_payload[4],
                        )
                    return
                self.st.ws_loading = False
                self.st.ws_error = err
                self.st.workspaces = rows if err is None else []
            if cache_payload is not None:
                kmux_tree.save_remote_ws_cache(
                    cache_payload[0],
                    cache_payload[1],
                    cache_payload[2],
                    session_cwds_by_host=cache_payload[3],
                    cwds_fetched_at_by_host=cache_payload[4],
                )
            self.notify()

        threading.Thread(target=worker, name='kmux-ws-fetch', daemon=True).start()

    def start_action(
        self,
        busy_label: str,
        fn: Any,
        *,
        refresh_after: bool = False,
        host_snapshot: str = '',
        exit_on_ok: bool = False,
        refresh_tree_after: bool = False,
    ) -> None:
        """Run an async TUI action with generation guarding and exception-safe busy cleanup (P1-6)."""
        with self.st.lock:
            self.st.action_gen += 1
            gen = self.st.action_gen
            self.st.busy_msg = busy_label
            self.st.toast = ''
        self.notify()

        def worker() -> None:
            ok = False
            msg = ''
            try:
                ok, msg = fn()
            except Exception as exc:
                ok, msg = (False, str(exc))
            finally:
                with self.st.lock:
                    stale = gen != self.st.action_gen
                    if not stale:
                        self.st.busy_msg = ''
                        if ok and exit_on_ok:
                            self.st.should_exit = True
                        else:
                            self.st.set_toast(msg, 'ok' if ok else 'err')
                self.notify()
            if stale:
                return
            if not (ok and exit_on_ok) and refresh_tree_after:
                time.sleep(0.15)
                with self.st.lock:
                    if gen != self.st.action_gen:
                        return
                self.refresh_tree(select_active=False)
                self.start_remote_tree_sync()
                self.notify()
            if not (ok and exit_on_ok) and refresh_after and host_snapshot:
                with self.st.lock:
                    same = (gen == self.st.action_gen and self.st.view == 'workspaces' and self.st.host == host_snapshot)
                if same:
                    self.start_fetch(host_snapshot)

        threading.Thread(target=worker, name='kmux-action', daemon=True).start()

    def enter_host(self, host: str, *, force_wake: bool = False) -> None:
        with self.st.lock:
            self.st.host = host
            self.st.view = 'workspaces'
            self.st.workspaces = []
            self.st.ws_error = None
            self.st.ws_idx = 0
            self.st.ws_scroll = 0
            self.st.ws_filter = ''
            self.st.mode = 'normal'
            self.st.toast = ''
        self.start_fetch(host, wake=True, force_wake=force_wake)

    def start_host_connect_inline(
        self,
        host: str,
        *,
        add_custom: bool = False,
        wake: bool = True,
        force_wake: bool = False,
    ) -> None:
        """Wake/connect `host` in the background and expand its sessions inline in the main tree."""
        target_host = (host or '').strip()
        if not target_host:
            return
        switched_group = False
        already = False
        gen = 0
        with self.st.lock:
            if add_custom:
                known = {(e.alias or '').strip() for e in self.st.hosts}
                if target_host not in known and target_host not in self.st.custom_hosts:
                    self.st.custom_hosts.append(target_host)
                if self.st.group_by != 'host':
                    self.st.group_by = 'host'
                    switched_group = True
            if target_host in self.st.waking_hosts:
                already = True
                self.st.set_toast(f'Already waking {_display_host(target_host)}…', 'info')
            elif target_host in self.st.connecting_hosts and not force_wake:
                already = True
                self.st.set_toast(f'Already connecting to {_display_host(target_host)}…', 'info')
            else:
                gen = self.st.connect_gens.get(target_host, 0) + 1
                self.st.connect_gens[target_host] = gen
                self.st.connecting_hosts.add(target_host)
                if force_wake:
                    self.st.waking_hosts[target_host] = 'waking…'
                else:
                    self.st.waking_hosts.pop(target_host, None)
                self.st.toast = ''
            if add_custom:
                flat_now = self.st.filtered_tree()
                self.st.tree_idx = kmux_tree.restore_selection_idx(
                    flat_now, ('host_header', target_host), self.st.tree_idx
                )
        if switched_group:
            self._persist_ui_state()
        self.notify()
        if already:
            return

        def worker() -> None:
            should_wake = (
                (wake or force_wake)
                and not shpool_mux.is_local_host(target_host)
                and (force_wake or self.st.host_can_wake(target_host))
            )
            if should_wake:
                def _on_wol_status(state: str, msg: str) -> None:
                    with self.st.lock:
                        if self.st.connect_gens.get(target_host) != gen:
                            return
                        if state == 'waking':
                            self.st.waking_hosts[target_host] = _format_waking_badge(msg)
                        elif state == 'ok':
                            self.st.waking_hosts.pop(target_host, None)
                            if msg:
                                self.st.set_toast(msg, 'info')
                        else:
                            self.st.waking_hosts.pop(target_host, None)
                    self.notify()

                attempted, awake_ok, wake_msg = shpool_mux.wake_host_interactive(
                    target_host,
                    force=force_wake,
                    on_status=_on_wol_status,
                )
                if attempted and not awake_ok:
                    with self.st.lock:
                        if self.st.connect_gens.get(target_host) != gen:
                            return
                        self.st.waking_hosts.pop(target_host, None)
                        self.st.connecting_hosts.discard(target_host)
                        self.st.set_toast(
                            wake_msg or f'{_display_host(target_host)}: Wake-on-LAN timed out',
                            'err',
                        )
                    self.notify()
                    return
                with self.st.lock:
                    if self.st.connect_gens.get(target_host) != gen:
                        return
                    self.st.waking_hosts.pop(target_host, None)
                self.notify()

            try:
                rows, err = shpool_mux.list_workspaces(target_host)
            except Exception as exc:
                rows, err = ([], str(exc))

            now = time.time()
            cache_to_save = None
            still_on_host = False
            with self.st.lock:
                if self.st.connect_gens.get(target_host) != gen:
                    return
                self.st.waking_hosts.pop(target_host, None)
                self.st.connecting_hosts.discard(target_host)
                if err is not None:
                    first_line = str(err).strip().splitlines()[0] if str(err).strip() else 'connection failed'
                    self.st.set_toast(f'{_display_host(target_host)}: {first_line}', 'err')
                else:
                    cur_flat = self.st.filtered_tree()
                    cur_it = (
                        cur_flat[self.st.tree_idx]
                        if (cur_flat and 0 <= self.st.tree_idx < len(cur_flat))
                        else None
                    )
                    still_on_host = bool(
                        cur_it and cur_it.get('kind') == 'host_header' and cur_it.get('host') == target_host
                    )
                    if not shpool_mux.is_local_host(target_host):
                        self.st.remote_ws_cache[target_host] = list(rows)
                        self.st.remote_fetched_at[target_host] = now
                        cache_to_save = (
                            {h: list(r) for h, r in self.st.remote_ws_cache.items()},
                            dict(self.st.remote_os_cache),
                            dict(self.st.remote_fetched_at),
                            {h: dict(m) for h, m in self.st.session_cwds_cache.items()},
                            dict(self.st.session_cwds_fetched_at),
                        )

            if err is not None:
                if not shpool_mux.is_local_host(target_host):
                    with suppress(Exception):
                        prepare_host_in_kitty(target_host, reopen_panel=True)
                self.notify()
                return

            if cache_to_save is not None:
                kmux_tree.save_remote_ws_cache(
                    cache_to_save[0],
                    cache_to_save[1],
                    cache_to_save[2],
                    session_cwds_by_host=cache_to_save[3],
                    cwds_fetched_at_by_host=cache_to_save[4],
                )
            self.refresh_tree(select_active=False)
            with self.st.lock:
                if self.st.connect_gens.get(target_host) != gen:
                    return
                new_flat = self.st.filtered_tree()
                first_sess_idx = next(
                    (
                        i
                        for i, it in enumerate(new_flat)
                        if it.get('kind') == 'session' and it.get('host') == target_host
                    ),
                    None,
                )
                disp = _display_host(target_host)
                if first_sess_idx is not None:
                    if still_on_host and self.st.view == 'tree' and self.st.mode == 'normal':
                        self.st.tree_idx = first_sess_idx
                    else:
                        cnt = len(rows)
                        self.st.set_toast(
                            f"Connected to {disp} ({cnt} workspace{'s' if cnt != 1 else ''})",
                            'ok',
                        )
                else:
                    if still_on_host and self.st.view == 'tree' and self.st.mode == 'normal':
                        self.st.tree_idx = kmux_tree.restore_selection_idx(
                            new_flat, ('host_header', target_host), self.st.tree_idx
                        )
                    self.st.set_toast(
                        f'{disp} connected (no workspaces — press Enter or n to create)',
                        'info',
                    )
            self.notify()

        threading.Thread(target=worker, name=f'kmux-connect-{target_host}', daemon=True).start()

    def _trigger_wake_host(self, host: str) -> None:
        target_host = (host or '').strip()
        if not target_host:
            return
        if not self.st.host_can_wake(target_host):
            self.st.set_toast(f'{_display_host(target_host)} has no Wake-on-LAN configured', 'info')
            return
        self.start_host_connect_inline(target_host, wake=True, force_wake=True)

    def dismiss_popup(self, opened: bool = False) -> bool:
        """Hide persistent popup and return True if staying resident, False to exit."""
        with self.st.lock:
            self.st.action_gen += 1
            self.st.busy_msg = ''
        if not self.persistent:
            return False
        if self.visible_flag:
            if opened:
                with suppress(OSError):
                    with open(self.visible_flag, 'w', encoding='utf-8') as f:
                        f.write('opened')
            else:
                panel_proto.cleanup_panel_files([self.visible_flag])
        ok_hide = _send_panel_rc(self.rc_sock, 'resize-os-window', {'action': 'hide'}, no_response=False)
        if self.parent_kitty_pid > 1:
            _activate_macos_pid(self.parent_kitty_pid)
        return ok_hide

    def reload_for_wake(self) -> None:
        new_host = ''
        if self.host_file and os.path.exists(self.host_file):
            with suppress(OSError):
                with open(self.host_file, encoding='utf-8') as f:
                    new_host = f.read().strip()
        if self._enter_tabs_mode_from_token(new_host):
            return
        hosts_fresh = discover_ssh_hosts()
        with self.st.lock:
            self.st.action_gen += 1
            self.st.hosts = hosts_fresh
            self.st.tree_filter = ''
            self.st.host_filter = ''
            self.st.ws_filter = ''
            self.st.mode = 'normal'
            self.st.input_buf = ''
            self.st.busy_msg = ''
            self.st.toast = ''
            self.st.should_exit = False
            self.st.fetch_gen += 1
            self.st.view = 'tree'
            self.st.ws_loading = False
            self.st.ws_error = None
            self.st.attach_target = 'current'
            self.st.attach_target_label = ''
            if new_host:
                self.st.host = new_host
                for idx, entry in enumerate(hosts_fresh):
                    if entry.alias == new_host:
                        self.st.host_idx = idx
                        break
        self.refresh_tree(select_active=True)
        self.start_remote_tree_sync()

    # --- Event handlers ---

    def _handle_filter_event(self, ev: str) -> None:
        st = self.st
        if ev == 'ESC':
            st.mode = 'normal'
            if st.view == 'tree':
                st.tree_filter, st.tree_idx = '', 0
            elif st.view == 'hosts':
                st.host_filter, st.host_idx = '', 0
            else:
                st.ws_filter, st.ws_idx = '', 0
        elif ev == 'ENTER':
            st.mode = 'normal'
        elif ev in ('BS', 'BACKSPACE'):
            if st.view == 'tree':
                st.tree_filter, st.tree_idx = st.tree_filter[:-1], 0
            elif st.view == 'hosts':
                st.host_filter, st.host_idx = st.host_filter[:-1], 0
            else:
                st.ws_filter, st.ws_idx = st.ws_filter[:-1], 0
        elif ev == 'CTRL_U':
            if st.view == 'tree':
                st.tree_filter, st.tree_idx = '', 0
            elif st.view == 'hosts':
                st.host_filter, st.host_idx = '', 0
            else:
                st.ws_filter, st.ws_idx = '', 0
        elif ev in ('UP', 'MOUSE_WHEEL_UP'):
            if st.view == 'tree':
                st.tree_idx = max(0, st.tree_idx - 1)
            elif st.view == 'hosts':
                st.host_idx = max(0, st.host_idx - 1)
            else:
                st.ws_idx = max(0, st.ws_idx - 1)
        elif ev in ('DOWN', 'MOUSE_WHEEL_DOWN'):
            if st.view == 'tree':
                st.tree_idx = min(max(0, len(st.filtered_tree()) - 1), st.tree_idx + 1)
            elif st.view == 'hosts':
                st.host_idx = min(max(0, len(st.filtered_hosts()) - 1), st.host_idx + 1)
            else:
                st.ws_idx = min(max(0, len(st.filtered_workspaces()) - 1), st.ws_idx + 1)
        elif ev.startswith('MOUSE_PRESS:') and st.view == 'tree':
            self._handle_tree_mouse_press(ev, st.filtered_tree(), buttons_only=True)
        elif ev in ('CTRL_F', 'TOGGLE_FIND') and st.view == 'tree':
            self.enter_tabs_search_mode()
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

    def _handle_prompt_event(self, ev: str) -> None:
        st = self.st
        if ev == 'ESC':
            st.mode = 'normal'
            st.input_buf = ''
        elif ev in ('BS', 'BACKSPACE'):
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
                    if st.view == 'tree':
                        self.start_host_connect_inline(val, add_custom=True)
                    else:
                        self.enter_host(val)
            elif mode == 'prompt_new':
                host = st.host
                wname = val or 'main'
                target_wid = st.attach_target or 'current'
                if target_wid == 'current':
                    cur_w = self._read_current_os_wid()
                    if cur_w is not None:
                        target_wid = str(cur_w)
                self.start_action(
                    f"Creating workspace '{wname}' on {host}…",
                    lambda h=host, n=wname, d=self.remote_dir, tw=target_wid: create_workspace_in_kitty(
                        h, n, remote_dir=d, target_os_wid=tw
                    ),
                    exit_on_ok=True,
                )
            elif mode == 'prompt_rename':
                if val and st.target_ws_id:
                    host = st.target_host or st.host
                    wid = st.target_ws_id
                    in_tree = st.view == 'tree'
                    self.start_action(
                        f"Renaming to '{val}'…",
                        lambda h=host, w=wid, n=val: (
                            (lambda r: (r[0], f"Renamed to '{n}'" if r[0] else r[1]))(
                                shpool_mux.rename_workspace(h, w, n)
                            )
                        ),
                        refresh_after=(not in_tree),
                        host_snapshot=host,
                        refresh_tree_after=in_tree,
                    )
        elif ev.startswith('CHAR:'):
            st.input_buf += ev[5:]

    def _handle_modal_event(self, ev: str) -> bool:
        st = self.st
        if st.mode == 'filter':
            self._handle_filter_event(ev)
            return True
        if st.mode in ('prompt_host', 'prompt_new', 'prompt_rename'):
            self._handle_prompt_event(ev)
            return True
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
                    self.start_action(
                        f'Setting color to {chosen}…',
                        lambda sn=sname, col=chosen: (
                            (lambda r: (r[0], f'Color set to {col}' if r[0] else r[1]))(
                                set_session_color_in_kitty(sn, col)
                            )
                        ),
                    )
            elif ev == 'ESC':
                st.mode = 'normal'
            return True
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
                dest_ow, dest_sn, dest_lbl, tid = (
                    chosen_t['os_wid'], chosen_t['session_name'], chosen_t['label'], st.move_tab_id,
                )
                self.start_action(
                    f'Moving tab to {dest_lbl}…',
                    lambda ow=dest_ow, sn=dest_sn, t=tid: move_tab_to_session_in_kitty(ow, sn, t),
                    exit_on_ok=True,
                )
            return True
        if st.mode == 'move_win':
            targets = st.move_targets[:9]
            total_opts = len(targets) + 1  # last slot is [n] new window
            chosen_new = False
            chosen_win: dict[str, Any] | None = None
            if ev == 'ESC':
                st.mode = 'normal'
            elif ev in ('LEFT', 'CHAR:h', 'UP', 'CHAR:k', 'SHIFT_TAB'):
                st.move_win_idx = (st.move_win_idx - 1) % total_opts
            elif ev in ('RIGHT', 'CHAR:l', 'DOWN', 'CHAR:j', 'TAB', 'CHAR:m'):
                st.move_win_idx = (st.move_win_idx + 1) % total_opts
            elif ev == 'ENTER':
                if st.move_win_idx >= len(targets):
                    chosen_new = True
                else:
                    chosen_win = targets[st.move_win_idx]
            elif ev in ('CHAR:n', 'CHAR:N'):
                chosen_new = True
            elif ev.startswith('CHAR:') and ev[5:] in '123456789':
                want_num = int(ev[5:])
                match_w = next((w for w in targets if w['win_num'] == want_num), None)
                if match_w is None:
                    st.mode = 'normal'
                    st.set_toast(f'Window {want_num} not found', 'info')
                else:
                    chosen_win = match_w

            if chosen_new or chosen_win is not None:
                host, wid, wname = st.target_host, st.target_ws_id, st.target_ws_name
                f_idx, src_ow, sname = st.target_tab_idx, st.target_src_os_wid, st.target_session_name
                is_move = (
                    st.move_win_action == 'move'
                    and src_ow is not None
                    and bool(sname)
                )
                verb = 'Moving' if is_move else 'Attaching'
                st.mode = 'normal'
                if host and wid:
                    if chosen_new:
                        self.start_action(
                            f'{verb} {host}:{wname} to new window…',
                            lambda h=host, w=wid, fi=f_idx, fm=is_move, sow=src_ow, sn=sname: open_workspace_in_kitty(
                                h, w, target_os_wid='new', focus_tab_idx=fi, force_move=fm,
                                src_os_wid=sow, session_name=sn,
                            ),
                            exit_on_ok=True,
                        )
                    elif chosen_win is not None:
                        dest_wid = str(chosen_win['os_wid'])
                        want_num = chosen_win['win_num']
                        self.start_action(
                            f'{verb} {host}:{wname} to Window {want_num}…',
                            lambda h=host, w=wid, tw=dest_wid, fi=f_idx, fm=is_move, sow=src_ow, sn=sname: open_workspace_in_kitty(
                                h, w, target_os_wid=tw, focus_tab_idx=fi, force_move=fm,
                                src_os_wid=sow, session_name=sn,
                            ),
                            exit_on_ok=True,
                        )
            return True
        if st.mode == 'confirm_kill':
            if ev in ('CHAR:y', 'CHAR:Y'):
                host = st.target_host or st.host
                wid, wname, in_tree = st.target_ws_id, st.target_ws_name, (st.view == 'tree')
                st.mode = 'normal'
                self.start_action(
                    f"Killing workspace '{wname}'…",
                    lambda h=host, w=wid: shpool_mux.kill_workspace(h, w),
                    refresh_after=(not in_tree),
                    host_snapshot=host,
                    refresh_tree_after=in_tree,
                )
            elif ev in ('CHAR:n', 'CHAR:N', 'ESC', 'ENTER'):
                st.mode = 'normal'
            return True
        return False

    def _handle_tabs_event(self, ev: str) -> bool:
        st = self.st
        t_rows = st.filtered_tabs()
        if ev == 'ESC':
            if st.tabs_query:
                st.tabs_query, st.tabs_idx, st.tabs_scroll = '', 0, 0
            else:
                if not self.dismiss_popup(opened=False):
                    self.running = False
                return False
        elif ev == 'TOGGLE_FIND':
            if not self.dismiss_popup(opened=False):
                self.running = False
            return False
        elif ev in ('UP', 'SHIFT_TAB', 'CTRL_P', 'CTRL_K', 'MOUSE_WHEEL_UP'):
            if t_rows:
                st.tabs_idx = (st.tabs_idx - 1) % len(t_rows)
        elif ev in ('DOWN', 'TAB', 'CTRL_N', 'MOUSE_WHEEL_DOWN'):
            if t_rows:
                st.tabs_idx = (st.tabs_idx + 1) % len(t_rows)
        elif ev == 'HOME':
            st.tabs_idx, st.tabs_scroll = 0, 0
        elif ev == 'END':
            if t_rows:
                st.tabs_idx = len(t_rows) - 1
        elif ev in ('BS', 'BACKSPACE'):
            if st.tabs_query:
                st.tabs_query = st.tabs_query[:-1]
                st.tabs_idx, st.tabs_scroll = 0, 0
        elif ev == 'CTRL_U':
            if st.tabs_query:
                st.tabs_query, st.tabs_idx, st.tabs_scroll = '', 0, 0
        elif ev == 'CTRL_W':
            if st.tabs_query:
                q2 = st.tabs_query.rstrip()
                sp = q2.rfind(' ')
                st.tabs_query = q2[: sp + 1] if sp >= 0 else ''
                st.tabs_idx, st.tabs_scroll = 0, 0
        elif ev == 'CTRL_S':
            if st.tabs_action != 'join_pane':
                st.view = 'tree'
                st.mode = 'normal'
                self.refresh_tree(select_active=True)
                self.start_remote_tree_sync()
        elif ev.startswith('MOUSE_PRESS:'):
            parts = ev.split(':')
            if len(parts) == 4:
                try:
                    btn, col, row = int(parts[1]), int(parts[2]), int(parts[3])
                except ValueError:
                    btn, col, row = -1, 0, 0
                if btn == 0 and row in st.ui_row_map and st.ui_row_cols[0] <= col <= st.ui_row_cols[1]:
                    idx = st.ui_row_map[row]
                    if 0 <= idx < len(t_rows):
                        st.tabs_idx = idx
                        return self._handle_tabs_event('ENTER')
        elif ev == 'ENTER':
            if t_rows and 0 <= st.tabs_idx < len(t_rows):
                chosen = t_rows[st.tabs_idx]
                ow_id = int(chosen.get('os_wid') or 0)
                sname = chosen.get('session_name') or '__local__'
                tid = chosen.get('tab_id')
                label = chosen.get('label') or chosen.get('title') or 'tab'
                target_to = _KITTY_TO or os.environ.get('KMUX_KITTY_TO') or os.environ.get('SP_KITTY_TO', '')
                if st.tabs_action == 'join_pane':
                    src_wid = int(st.join_src_wid or 0)
                    if not src_wid or tid is None:
                        st.set_toast('Missing source pane or destination tab', 'err')
                        return True
                    if self.persistent and _direct_kitty_unix_sock(target_to):
                        ok_jp, err_jp = join_pane_to_tab_in_kitty(src_wid, ow_id, int(tid))
                        if ok_jp:
                            if not self.dismiss_popup(opened=True):
                                self.st.should_exit = True
                                self.running = False
                            return False
                        st.set_toast(err_jp or f'Failed to join pane into {label}', 'err')
                    else:
                        self.start_action(
                            f'Joining pane into {label}…',
                            lambda sw=src_wid, ow=ow_id, ti=int(tid): join_pane_to_tab_in_kitty(sw, ow, ti),
                            exit_on_ok=True,
                        )
                elif self.persistent and _direct_kitty_unix_sock(target_to):
                    ok_sw, err_sw = switch_session_in_kitty(ow_id, sname, tab_id=tid)
                    if ok_sw:
                        if not self.dismiss_popup(opened=True):
                            self.st.should_exit = True
                            self.running = False
                        return False
                    st.set_toast(err_sw or f'Failed to jump to {label}', 'err')
                else:
                    self.start_action(
                        f'Jumping to {label}…',
                        lambda ow=ow_id, sn=sname, ti=tid: switch_session_in_kitty(ow, sn, tab_id=ti),
                        exit_on_ok=True,
                    )
        elif ev.startswith('CHAR:'):
            st.tabs_query += ev[5:]
            st.tabs_idx, st.tabs_scroll = 0, 0
        return True

    def _handle_tree_mouse_press(
        self,
        ev: str,
        t_items: list[dict[str, Any]],
        *,
        buttons_only: bool = False,
    ) -> None:
        parts = ev.split(':')
        if len(parts) != 4:
            return
        try:
            btn, col, row = int(parts[1]), int(parts[2]), int(parts[3])
        except ValueError:
            return
        if btn != 0:
            return
        st = self.st
        exp_rect = st.ui_buttons.get('expand_all')
        if exp_rect is not None and row == exp_rect[0] and exp_rect[1] <= col <= exp_rect[2]:
            st.toggle_expand_all()
            self._persist_ui_state()
            return
        search_rect = st.ui_buttons.get('search_tabs')
        if search_rect is not None and row == search_rect[0] and search_rect[1] <= col <= search_rect[2]:
            self.enter_tabs_search_mode()
            return
        row_btns = st.ui_row_buttons.get(row)
        if row_btns:
            for act, c0, c1, payload in row_btns:
                if c0 <= col <= c1:
                    if row in st.ui_row_map:
                        idx = st.ui_row_map[row]
                        if 0 <= idx < len(t_items):
                            st.tree_idx = idx
                    if act == 'attach_all_host':
                        if st.mode == 'filter':
                            st.mode = 'normal'
                        cur_w = self._read_current_os_wid()
                        cur_wid_str = str(cur_w) if cur_w is not None else 'current'
                        self._trigger_attach_all_host(
                            str(payload.get('host') or ''),
                            list(payload.get('ws_ids') or ()),
                            cur_wid_str,
                        )
                    return
        if buttons_only:
            return
        if row in st.ui_row_map and st.ui_row_cols[0] <= col <= st.ui_row_cols[1]:
            idx = st.ui_row_map[row]
            if 0 <= idx < len(t_items):
                st.tree_idx = idx
                clicked = t_items[idx]
                if (
                    clicked.get('kind') == 'session'
                    and clicked.get('_expandable')
                    and st.ui_chevron_cols[0] <= col <= st.ui_chevron_cols[1]
                ):
                    skey = clicked.get('session_key') or ''
                    if skey:
                        if skey in st.expanded_sessions:
                            st.expanded_sessions.discard(skey)
                        else:
                            st.expanded_sessions.add(skey)
                        self._persist_ui_state()

    def _handle_tree_event(self, ev: str) -> bool:
        st = self.st
        t_items = st.filtered_tree()
        cur_item = t_items[st.tree_idx] if (t_items and 0 <= st.tree_idx < len(t_items)) else None
        cur_w = self._read_current_os_wid()
        cur_wid_str = str(cur_w) if cur_w is not None else 'current'

        if ev == 'ESC':
            if st.tree_filter:
                st.tree_filter, st.tree_idx = '', 0
            else:
                if not self.dismiss_popup(opened=False):
                    self.running = False
                return False
        elif ev in ('UP', 'CHAR:k', 'MOUSE_WHEEL_UP'):
            st.tree_idx = max(0, st.tree_idx - 1)
        elif ev in ('DOWN', 'CHAR:j', 'MOUSE_WHEEL_DOWN'):
            st.tree_idx = min(max(0, len(t_items) - 1), st.tree_idx + 1)
        elif ev.startswith('MOUSE_PRESS:'):
            self._handle_tree_mouse_press(ev, t_items)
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
                    self._persist_ui_state()
                else:
                    if skey not in st.expanded_sessions:
                        st.expanded_sessions.add(skey)
                        self._persist_ui_state()
                    new_items = st.filtered_tree()
                    tab_idx = kmux_tree.find_active_tab_idx(new_items, preferred_session_key=skey)
                    if tab_idx is not None:
                        st.tree_idx = tab_idx
                    else:
                        sess_idx = kmux_tree.restore_selection_idx(new_items, ('session', skey), st.tree_idx)
                        if sess_idx + 1 < len(new_items) and new_items[sess_idx + 1].get('kind') == 'tab':
                            st.tree_idx = sess_idx + 1
                        else:
                            st.tree_idx = sess_idx
        elif ev in ('LEFT', 'CHAR:h'):
            if cur_item:
                if cur_item.get('kind') == 'tab':
                    pkey = cur_item.get('parent_key') or ''
                    st.expanded_sessions.discard(pkey)
                    self._persist_ui_state()
                    new_items = st.filtered_tree()
                    for idx, it in enumerate(new_items):
                        if it.get('kind') == 'session' and it.get('session_key') == pkey:
                            st.tree_idx = idx
                            break
                elif cur_item.get('kind') == 'session':
                    st.expanded_sessions.discard(cur_item.get('session_key') or '')
                    self._persist_ui_state()
        elif ev == 'TAB':
            st.toggle_expand_all()
            self._persist_ui_state()
        elif ev == 'SHIFT_TAB':
            if st.expanded_sessions:
                prev_key = kmux_tree.selection_key_for_item(cur_item)
                if st.tree_filter.strip():
                    st.expanded_sessions.difference_update(st.expandable_session_keys())
                else:
                    st.expanded_sessions.clear()
                st.tree_idx = kmux_tree.restore_selection_idx(st.filtered_tree(), prev_key, st.tree_idx)
                self._persist_ui_state()
            else:
                st.toggle_expand_all()
                self._persist_ui_state()
        elif ev in ('CHAR:f', 'CTRL_F', 'TOGGLE_FIND'):
            self.enter_tabs_search_mode()
        elif ev == 'CHAR:v':
            prev_key = kmux_tree.selection_key_for_item(cur_item)
            st.group_by = 'window' if st.group_by == 'host' else 'host'
            st.tree_idx = kmux_tree.restore_selection_idx(st.filtered_tree(), prev_key, 0)
            st.tree_scroll = 0
            self._persist_ui_state()
        elif ev in ('CHAR:K', 'CHAR:J'):
            if st.group_by != 'window':
                st.set_toast('Press v to switch to by-window view to reorder', 'info')
            elif cur_item and cur_item.get('kind') == 'session' and cur_item.get('attached_here'):
                ow_id, sname, skey = cur_item['os_wid'], cur_item['session_name'], cur_item.get('session_key')
                direction = 'up' if ev == 'CHAR:K' else 'down'
                ok_r, err_r = reorder_session_in_kitty(ow_id, sname, direction)
                if not ok_r:
                    st.set_toast(err_r or 'Reorder failed', 'err')
                else:
                    st.tree_idx = kmux_tree.restore_selection_idx(
                        st.filtered_tree(), ('session', skey), st.tree_idx
                    )
            else:
                st.set_toast('Select an open session to reorder', 'info')
        elif ev == 'CHAR:r':
            self.refresh_tree(select_active=False)
            self.start_remote_tree_sync()
            st.set_toast('Refreshed', 'ok')
        elif ev in ('CHAR:w', 'CHAR:W'):
            if cur_item and cur_item.get('kind') in ('host_header', 'session', 'tab') and cur_item.get('host'):
                self._trigger_wake_host(str(cur_item['host']))
            else:
                st.set_toast('Select a host to Wake-on-LAN', 'info')
        elif ev == 'CHAR:R':
            if cur_item and cur_item.get('kind') in ('host_header', 'session', 'tab') and cur_item.get('host'):
                th = cur_item['host']
                self.start_action(
                    f'Resetting SSH ControlMaster for {th}…',
                    lambda h=th: (True, reset_control_master(h)),
                    refresh_tree_after=True,
                )
            else:
                st.set_toast('Select a host or session to reset SSH', 'info')
        elif ev == 'CHAR:A':
            if cur_item and cur_item.get('kind') in ('host_header', 'session', 'tab') and cur_item.get('host'):
                th = str(cur_item['host'])
                ws_ids = (
                    list(cur_item.get('attachable_ws_ids') or ())
                    if cur_item.get('kind') == 'host_header'
                    else st.attachable_ws_ids_for_host(th)
                )
                self._trigger_attach_all_host(th, ws_ids, cur_wid_str)
            else:
                st.set_toast('Select a host or session to attach all', 'info')
        elif ev in ('CHAR:H', 'CHAR:a'):
            if (
                ev == 'CHAR:a'
                and cur_item
                and cur_item.get('kind') == 'host_header'
                and cur_item.get('host')
                and cur_item.get('attachable_ws_ids')
            ):
                self._trigger_attach_all_host(
                    str(cur_item['host']),
                    list(cur_item.get('attachable_ws_ids') or ()),
                    cur_wid_str,
                )
            else:
                st.attach_target = cur_wid_str
                st.attach_target_label = ''
                st.input_buf = ''
                st.mode = 'prompt_host'
        elif ev in ('CHAR:n', 'CHAR:N'):
            target_w = 'new' if ev == 'CHAR:N' else cur_wid_str
            target_lbl = 'New Window' if ev == 'CHAR:N' else 'Current Window'
            if cur_item and cur_item.get('kind') in ('host_header', 'session', 'tab'):
                st.host = cur_item['host']
                st.attach_target = target_w
                st.input_buf = ''
                st.mode = 'prompt_new'
            else:
                st.attach_target = target_w
                st.attach_target_label = target_lbl
                st.input_buf = ''
                st.mode = 'prompt_host'
        elif ev == 'CHAR:m':
            self._prepare_move(cur_item)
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
            self._trigger_detach(cur_item)
        elif ev == 'CHAR:e':
            self._prepare_rename(cur_item)
        elif ev in ('CHAR:x', 'DEL', 'DELETE'):
            self._prepare_kill(cur_item)
        elif ev == 'ENTER':
            self._trigger_tree_enter(cur_item, cur_wid_str)
        return True

    def _trigger_attach_all_host(self, host: str, ws_ids: list[str], target_wid: str) -> None:
        st = self.st
        clean_ids = [w for w in ws_ids if w]
        if not host or not clean_ids:
            disp = _display_host(host) if host else 'host'
            st.set_toast(f'All sessions on {disp} are already attached', 'info')
            return
        disp = _display_host(host)
        n = len(clean_ids)
        self.start_action(
            f'Attaching {n} session{"s" if n != 1 else ""} on {disp}…',
            lambda h=host, ids=list(clean_ids), tw=target_wid: attach_all_workspaces_in_kitty(
                h, ids, target_os_wid=tw,
            ),
            exit_on_ok=True,
        )

    def _prepare_move(self, cur_item: dict[str, Any] | None) -> None:
        if cur_item and cur_item.get('kind') == 'tab':
            self._prepare_move_tab(cur_item)
        elif cur_item and cur_item.get('kind') == 'session':
            self._prepare_move_win(cur_item)
        else:
            self.st.set_toast('Select a session or tab to move', 'info')

    def _prepare_move_tab(self, cur_item: dict[str, Any] | None) -> None:
        st = self.st
        if not (cur_item and cur_item.get('kind') == 'tab'):
            st.set_toast('Expand a session and select a tab to move', 'info')
            return
        if cur_item.get('attached_here') and not cur_item.get('snapshot_verified', True):
            st.set_toast('Registry snapshot unavailable — press r or reload Kitty', 'err')
            return
        if not cur_item.get('attached_here') or not cur_item.get('tab_id'):
            st.set_toast('Attach session first to move its tabs', 'info')
            return
        src_h, src_ow, src_sn = cur_item['host'], cur_item.get('os_wid'), cur_item.get('session_name') or ''
        targets_m: list[dict[str, Any]] = []
        for grp in st.host_groups:
            if grp.get('host') != src_h:
                continue
            for sess in grp.get('sessions') or []:
                if not sess.get('attached_here') or not sess.get('snapshot_verified', True):
                    continue
                s_ow, s_sn = sess.get('os_wid'), sess.get('session_name') or ''
                if s_ow == src_ow and s_sn == src_sn:
                    continue
                wn = int(sess.get('win_num') or 0)
                s_lbl = sess.get('ws_name') or ('local' if s_sn == '__local__' else s_sn)
                if s_ow != src_ow and wn:
                    s_lbl = f'{s_lbl} (W{wn})'
                targets_m.append({'os_wid': s_ow, 'session_name': s_sn, 'label': s_lbl})
        if not targets_m:
            st.set_toast(f'No other open {_display_host(src_h)} session', 'info')
            return
        st.move_tab_id = int(cur_item['tab_id'])
        st.move_tab_title = cur_item.get('title') or 'tab'
        st.move_tab_targets = targets_m
        st.move_tab_idx = 0
        st.mode = 'move_tab'

    def _prepare_move_win(self, cur_item: dict[str, Any] | None, *, action: str = 'move') -> None:
        st = self.st
        is_detached_tab = bool(
            action == 'attach'
            and cur_item
            and cur_item.get('kind') == 'tab'
            and not cur_item.get('attached_here')
        )
        if not (cur_item and (cur_item.get('kind') == 'session' or is_detached_tab)):
            st.set_toast('Select a session to move', 'info')
            return
        if cur_item.get('attached_here') and not cur_item.get('snapshot_verified', True):
            st.set_toast('Registry snapshot unavailable — press r or reload Kitty', 'err')
            return
        if not is_detached_tab and (not cur_item.get('is_shpool') or not cur_item.get('ws_id')):
            st.set_toast('Local unmanaged tabs cannot be moved here', 'info')
            return
        if not cur_item.get('ws_id'):
            st.set_toast('Workspace ID unavailable for this item', 'info')
            return
        cur_w = self._read_current_os_wid()
        targets = st.os_window_choices(current_os_wid=cur_w)[:9]
        st.target_host = cur_item['host']
        st.target_ws_id = cur_item['ws_id']
        st.target_ws_name = cur_item.get('ws_name') or cur_item['ws_id']
        st.target_src_os_wid = cur_item.get('os_wid') if cur_item.get('attached_here') else None
        st.target_session_name = cur_item.get('session_name') or ''
        st.target_tab_idx = cur_item.get('tab_idx') if cur_item.get('kind') == 'tab' else None
        st.move_targets = targets
        eff_action = 'attach' if (action == 'attach' or not cur_item.get('attached_here')) else 'move'
        st.move_win_action = eff_action
        if eff_action == 'attach':
            st.move_win_idx = next((i for i, w in enumerate(targets) if w.get('is_current')), 0)
        else:
            st.move_win_idx = next(
                (i for i, w in enumerate(targets) if w.get('os_wid') != st.target_src_os_wid),
                len(targets),
            )
        st.mode = 'move_win'

    def _trigger_detach(self, cur_item: dict[str, Any] | None) -> None:
        st = self.st
        if cur_item and cur_item.get('kind') == 'tab':
            st.set_toast('Select the session row to detach', 'info')
            return
        if not (cur_item and cur_item.get('kind') == 'session'):
            return
        if cur_item.get('attached_here') and not cur_item.get('snapshot_verified', True):
            st.set_toast('Registry snapshot unavailable — press r or reload Kitty', 'err')
        elif not cur_item.get('is_shpool'):
            st.set_toast('Local unmanaged tabs cannot be detached', 'info')
        elif not cur_item.get('attached_here'):
            st.set_toast('Session is not attached in Kitty', 'info')
        else:
            ow_id, sname = cur_item['os_wid'], cur_item['session_name']
            label = f"{cur_item['host']}:{cur_item['ws_name']}"
            self.start_action(
                f'Detaching {label}…',
                lambda ow=ow_id, sn=sname, lb=label: (
                    (lambda r: (r[0], f'Detached {lb}' if r[0] else r[1]))(detach_session_in_kitty(ow, sn))
                ),
                refresh_tree_after=True,
            )

    def _prepare_rename(self, cur_item: dict[str, Any] | None) -> None:
        st = self.st
        if cur_item and cur_item.get('kind') == 'tab':
            st.set_toast('Select the session row to rename', 'info')
            return
        if not (cur_item and cur_item.get('kind') == 'session'):
            return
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

    def _prepare_kill(self, cur_item: dict[str, Any] | None) -> None:
        st = self.st
        if cur_item and cur_item.get('kind') == 'tab':
            st.set_toast('Select the session row to kill', 'info')
            return
        if not (cur_item and cur_item.get('kind') == 'session'):
            return
        if cur_item.get('attached_here') and not cur_item.get('snapshot_verified', True):
            st.set_toast('Registry snapshot unavailable — press r or reload Kitty', 'err')
        elif not cur_item.get('is_shpool'):
            st.set_toast('Local unmanaged tabs cannot be killed here', 'info')
        else:
            st.target_host = cur_item['host']
            st.target_ws_id = cur_item['ws_id']
            st.target_ws_name = cur_item['ws_name']
            st.mode = 'confirm_kill'

    def _trigger_tree_enter(self, cur_item: dict[str, Any] | None, cur_wid_str: str) -> None:
        if cur_item is None:
            return
        st = self.st
        kind = cur_item.get('kind')
        if kind == 'window_header':
            st.attach_target = str(cur_item['os_wid'])
            st.attach_target_label = f"Window {cur_item.get('win_num', 1)}"
            st.input_buf = ''
            st.mode = 'prompt_host'
        elif kind == 'host_header':
            host = cur_item['host']
            if not cur_item.get('disconnected') and int(cur_item.get('session_count') or 0) == 0:
                st.host = host
                st.attach_target = cur_wid_str
                st.attach_target_label = ''
                st.input_buf = ''
                st.mode = 'prompt_new'
            else:
                self.start_host_connect_inline(host, wake=bool(cur_item.get('disconnected')))
        elif kind == 'session':
            if cur_item.get('attached_here'):
                if not cur_item.get('snapshot_verified', True):
                    st.set_toast('Registry snapshot unavailable — press r or reload Kitty', 'err')
                    return
                ow_id, sname = cur_item['os_wid'], cur_item['session_name']
                label = (
                    f"{_display_host(cur_item['host'])}:{cur_item['ws_name']}"
                    if cur_item.get('is_shpool')
                    else 'local'
                )
                self.start_action(
                    f'Switching to {label}…',
                    lambda ow=ow_id, sn=sname: switch_session_in_kitty(ow, sn),
                    exit_on_ok=True,
                )
            else:
                self._prepare_move_win(cur_item, action='attach')
        elif kind == 'tab':
            if cur_item.get('attached_here'):
                if not cur_item.get('snapshot_verified', True):
                    st.set_toast('Registry snapshot unavailable — press r or reload Kitty', 'err')
                    return
                ow_id, sname, tid = cur_item['os_wid'], cur_item['session_name'], cur_item.get('tab_id')
                label = cur_item.get('title') or cur_item.get('ws_name') or 'tab'
                self.start_action(
                    f'Jumping to {label}…',
                    lambda ow=ow_id, sn=sname, ti=tid: switch_session_in_kitty(ow, sn, tab_id=ti),
                    exit_on_ok=True,
                )
            else:
                self._prepare_move_win(cur_item, action='attach')

    def _handle_hosts_event(self, ev: str) -> bool:
        st = self.st
        items = st.filtered_hosts()
        if ev == 'ESC':
            if st.host_filter:
                st.host_filter, st.host_idx = '', 0
            elif st.return_to_tree:
                st.view = 'tree'
                st.attach_target = 'current'
                st.attach_target_label = ''
                self.refresh_tree(select_active=False)
            else:
                if not self.dismiss_popup(opened=False):
                    self.running = False
                return False
        elif ev in ('UP', 'CHAR:k', 'MOUSE_WHEEL_UP'):
            st.host_idx = max(0, st.host_idx - 1)
        elif ev in ('DOWN', 'CHAR:j', 'MOUSE_WHEEL_DOWN'):
            st.host_idx = min(max(0, len(items) - 1), st.host_idx + 1)
        elif ev in ('HOME', 'CHAR:g'):
            st.host_idx = 0
        elif ev in ('END', 'CHAR:G'):
            st.host_idx = max(0, len(items) - 1)
        elif ev == 'CHAR:c':
            st.mode, st.input_buf = 'prompt_host', ''
        elif ev in ('CHAR:w', 'CHAR:W'):
            if items and st.host_idx < len(items) and items[st.host_idx] is not None:
                th = items[st.host_idx].alias
                if st.host_can_wake(th):
                    self.enter_host(th, force_wake=True)
                else:
                    st.set_toast(f'{_display_host(th)} has no Wake-on-LAN configured', 'info')
        elif ev == 'CHAR:R':
            if items and st.host_idx < len(items) and items[st.host_idx] is not None:
                th = items[st.host_idx].alias
                self.start_action(f'Resetting SSH ControlMaster for {th}…', lambda h=th: (True, reset_control_master(h)))
        elif ev == 'ENTER':
            if items and st.host_idx < len(items):
                chosen = items[st.host_idx]
                if chosen is None:
                    st.mode, st.input_buf = 'prompt_host', ''
                else:
                    self.enter_host(chosen.alias)
        return True

    def _handle_workspaces_event(self, ev: str) -> bool:
        st = self.st
        rows = st.filtered_workspaces()
        if ev in ('ESC', 'BS', 'BACKSPACE'):
            if st.ws_filter:
                st.ws_filter, st.ws_idx = '', 0
            elif st.return_to_tree:
                with st.lock:
                    st.fetch_gen += 1
                    st.view = 'tree'
                    st.ws_loading = False
                    st.ws_error = None
                    st.toast = ''
                    st.attach_target = 'current'
                    st.attach_target_label = ''
                self.refresh_tree(select_active=False)
                self.start_remote_tree_sync()
            else:
                with st.lock:
                    st.fetch_gen += 1
                    st.view = 'hosts'
                    st.ws_loading = False
                    st.ws_error = None
                    st.toast = ''
        elif ev in ('UP', 'CHAR:k', 'MOUSE_WHEEL_UP'):
            st.ws_idx = max(0, st.ws_idx - 1)
        elif ev in ('DOWN', 'CHAR:j', 'MOUSE_WHEEL_DOWN'):
            st.ws_idx = min(max(0, len(rows) - 1), st.ws_idx + 1)
        elif ev in ('HOME', 'CHAR:g'):
            st.ws_idx = 0
        elif ev in ('END', 'CHAR:G'):
            st.ws_idx = max(0, len(rows) - 1)
        elif ev == 'CHAR:r':
            self.start_fetch(st.host)
        elif ev in ('CHAR:w', 'CHAR:W'):
            if st.host_can_wake(st.host):
                self.start_fetch(st.host, wake=True, force_wake=True)
            else:
                st.set_toast(f'{_display_host(st.host)} has no Wake-on-LAN configured', 'info')
        elif ev == 'CHAR:R':
            host = st.host
            self.start_action(
                f'Resetting SSH ControlMaster for {host}…',
                lambda h=host: (True, reset_control_master(h)),
                refresh_after=True,
                host_snapshot=host,
            )
        elif ev == 'CHAR:n':
            st.mode, st.input_buf = 'prompt_new', ''
        elif ev == 'CHAR:e':
            if rows and st.ws_idx < len(rows):
                ws = rows[st.ws_idx]
                st.target_host, st.target_ws_id = st.host, ws['id']
                st.target_ws_name = ws.get('name') or ws['id']
                st.input_buf = st.target_ws_name
                st.mode = 'prompt_rename'
        elif ev in ('CHAR:x', 'DEL', 'DELETE'):
            if rows and st.ws_idx < len(rows):
                ws = rows[st.ws_idx]
                st.target_host, st.target_ws_id = st.host, ws['id']
                st.target_ws_name = ws.get('name') or ws['id']
                st.mode = 'confirm_kill'
        elif ev == 'CHAR:o':
            if rows and st.ws_idx < len(rows):
                ws = rows[st.ws_idx]
                host, wid = st.host, ws['id']
                wname = ws.get('name') or wid
                self.start_action(
                    f"Opening workspace '{wname}' on {host} in new window…",
                    lambda h=host, w=wid: open_workspace_in_kitty(h, w, target_os_wid='new'),
                    exit_on_ok=True,
                )
        elif ev == 'ENTER':
            if rows and st.ws_idx < len(rows):
                ws = rows[st.ws_idx]
                host, wid = st.host, ws['id']
                wname = ws.get('name') or wid
                target_wid = st.attach_target or 'current'
                if target_wid == 'current':
                    cur_w = self._read_current_os_wid()
                    if cur_w is not None:
                        target_wid = str(cur_w)
                self.start_action(
                    f"Switching to workspace '{wname}' on {host}…",
                    lambda h=host, w=wid, tw=target_wid: open_workspace_in_kitty(h, w, target_os_wid=tw),
                    exit_on_ok=True,
                )
            elif not st.ws_loading and st.ws_error is None and not st.workspaces:
                st.mode, st.input_buf = 'prompt_new', ''
        return True

    def handle_event(self, ev: str) -> bool:
        """Process one decoded key event; return False to break the current event batch."""
        st = self.st
        if ev == 'EOF':
            self.running = False
            return False
        if ev in ('CTRL_C', 'TOGGLE_HIDE', 'CLOSE'):
            if not self.dismiss_popup(opened=False):
                self.running = False
            return False
        # P1-6: Ignore mutating/nav events while an async action is in flight (Esc cancels/clears busy)
        with st.lock:
            is_busy = bool(st.busy_msg)
        if is_busy:
            if ev == 'ESC':
                with st.lock:
                    st.action_gen += 1
                    st.busy_msg = ''
                    st.set_toast('Cancelled', 'info')
            return True
        if self._handle_modal_event(ev):
            return True
        if st.toast:
            st.toast = ''
        if st.view == 'tabs':
            return self._handle_tabs_event(ev)
        if ev == 'CHAR:q':
            if not self.dismiss_popup(opened=False):
                self.running = False
            return False
        if ev == 'CHAR:/':
            st.mode = 'filter'
            return True
        if st.view == 'tree':
            return self._handle_tree_event(ev)
        if st.view == 'hosts':
            return self._handle_hosts_event(ev)
        return self._handle_workspaces_event(ev)

    def run(self) -> None:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            print('kmux: interactive TUI requires a terminal (TTY).', file=sys.stderr)
            sys.exit(2)

        fd = sys.stdin.fileno()

        def on_winch(_sig: int, _frame: Any) -> None:
            self.notify()

        def on_usr1(_sig: int, _frame: Any) -> None:
            self.wake_reload = True
            self.notify()

        def on_term(_sig: int, _frame: Any) -> None:
            self.should_terminate = True
            self.running = False
            self.notify()

        # P1-6: Install SIGWINCH/SIGUSR1/SIGTERM/SIGHUP BEFORE publishing pid_file!
        prev_signals = tui_term.install_panel_signals(
            on_winch=on_winch,
            on_usr1=on_usr1,
            on_term=on_term,
        )
        if self.pid_file:
            with suppress(OSError):
                with open(self.pid_file, 'w', encoding='utf-8') as f:
                    f.write(str(os.getpid()))

        def _on_parent_dead() -> None:
            self.parent_dead = True
            self.should_terminate = True
            self.running = False
            self.notify()

        kitty_sock = _KITTY_TO or os.environ.get('KITTY_LISTEN_ON', '')
        watchdog = (
            panel_proto.start_parent_exit_watchdog(
                self.parent_kitty_pid,
                _on_parent_dead,
                kitty_sock=kitty_sock,
            )
            if self.parent_kitty_pid > 1
            else None
        )

        try:
            with tui_term.RawTerminal(fd=fd, alt_screen=True, mouse=True):
                init_mode_tok = ''
                if self.host_file and os.path.exists(self.host_file):
                    with suppress(OSError):
                        with open(self.host_file, encoding='utf-8') as f:
                            init_mode_tok = f.read().strip()
                if self._enter_tabs_mode_from_token(init_mode_tok):
                    pass
                elif self.start_in_tree:
                    self.refresh_tree(select_active=True)
                    self.start_remote_tree_sync()
                elif self.initial_host:
                    self.start_fetch(self.initial_host)

                need_render = True
                while self.running and not self.should_terminate and not self.parent_dead:
                    if need_render:
                        try:
                            sz = os.get_terminal_size()
                            cols, lines = sz.columns, sz.lines
                        except OSError:
                            cols, lines = 80, 24
                        with self.st.lock:
                            frame = _render_tui(self.st, cols, lines)
                        with suppress(OSError):
                            os.write(sys.stdout.fileno(), frame.encode('utf-8'))
                        need_render = False

                    read_timeout = (
                        None
                        if (watchdog is not None and watchdog.active)
                        else (5.0 if self.persistent else None)
                    )
                    events, woke = tui_term.read_key_events(
                        fd,
                        self.decoder,
                        wake_fd=self.wake.r_fd,
                        timeout=read_timeout,
                    )
                    if self.parent_dead or self.should_terminate:
                        break
                    if not events and not woke:
                        if (
                            self.persistent
                            and self.parent_kitty_pid > 1
                            and not panel_proto.is_parent_kitty_alive(self.parent_kitty_pid, kitty_sock=kitty_sock)
                        ):
                            self.parent_dead = True
                            self.should_terminate = True
                            break
                        continue
                    if woke:
                        self.wake.drain()
                        if self.should_terminate or self.parent_dead:
                            break
                        if self.wake_reload:
                            self.wake_reload = False
                            self.reload_for_wake()
                        with self.st.lock:
                            should_close = self.st.should_exit
                            if should_close:
                                self.st.should_exit = False
                        if should_close:
                            if not self.dismiss_popup(opened=True):
                                self.st.should_exit = True
                                self.running = False
                                break
                        need_render = True
                    for ev in events:
                        cont = self.handle_event(ev)
                        need_render = True
                        if not cont:
                            break
        finally:
            if watchdog is not None:
                watchdog.stop()
            tui_term.restore_panel_signals(prev_signals)
            self.wake.close()
            if self.pid_file:
                with suppress(OSError):
                    if os.path.exists(self.pid_file):
                        with open(self.pid_file, encoding='utf-8') as f:
                            if f.read().strip() == str(os.getpid()):
                                os.unlink(self.pid_file)
            was_visible = bool(self.visible_flag and os.path.exists(self.visible_flag))
            if self.parent_dead:
                panel_proto.close_self_panel_rc(
                    self.rc_sock,
                    extra_files=[self.visible_flag, self.host_file, self.tabs_file],
                )
            else:
                if self.visible_flag:
                    if self.st.should_exit:
                        with suppress(OSError):
                            with open(self.visible_flag, 'w', encoding='utf-8') as f:
                                f.write('opened')
                    else:
                        panel_proto.cleanup_panel_files([self.visible_flag])
                if self.parent_kitty_pid > 1 and (not self.should_terminate or was_visible):
                    _activate_macos_pid(self.parent_kitty_pid)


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
    _TuiController(
        initial_host=initial_host,
        remote_dir=remote_dir,
        parent_kitty_pid=parent_kitty_pid,
        pid_file=pid_file,
        visible_flag=visible_flag,
        rc_sock=rc_sock,
        host_file=host_file,
        tabs_file=tabs_file,
        registry_file=registry_file,
        registry_token=registry_token,
    ).run()


def main() -> None:
    parser = argparse.ArgumentParser(
        prog='kmux-ui',
        description='Kitty client workspace manager, floating popup TUI & host admin CLI for kitty-mux.',
        epilog=(
            'Examples:\n'
            '  kmux-ui                              Open interactive Workspace TUI\n'
            '  kmux-ui local                        Open Workspace TUI for this machine (local zmx)\n'
            '  kmux-ui local install-cli            Install local `kmux` CLI, `kmux-ui` symlink, and agent skill\n'
            '  kmux-ui devbox install-cli           Deploy `kmux` CLI & agent skill to devbox\n'
            '  kmux-ui devbox install-mux           Install Rust kmux-relay on devbox (prebuilt release, or --from-source)\n'
            '  kmux-ui mux-status                   Show active single-tunnel mux bridge status\n'
            '  kmux-ui devbox ls                    List workspaces on devbox\n'
            '  kmux-ui devbox new work              Create & open workspace "work" in current Kitty window (add --os-window for new window)\n'
            '  kmux-ui devbox work                  Attach (or create) workspace "work" in current Kitty window (add --os-window for new window)\n'
            '  kmux-ui devbox rename work prod      Rename workspace "work" -> "prod"\n'
            '  kmux-ui devbox kill work|--all       Kill workspace(s) and all their remote shells\n'
            '  kmux-ui devbox reset                 Reset SSH ControlMaster & stale sockets'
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
    sub_flags: list[str] = []
    if unknown:
        is_kill = len(args) >= 2 and args[1] in ('kill', 'rm')
        is_install_mux = len(args) >= 2 and args[1] == 'install-mux'
        bad = [
            u for u in unknown
            if not ((is_kill and u in ('--all', '-a')) or (is_install_mux and u == '--from-source'))
        ]
        if bad:
            parser.error(f'unrecognized arguments: {" ".join(bad)}')
        sub_flags = list(unknown)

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
    if first == 'mux-status':
        from kitty_mux import mux_bridge
        sys.exit(mux_bridge.main(['status']))
    if first in RESERVED_SUBCOMMANDS and first not in _known_ssh_hosts():
        print(f"kmux-ui: host is required before '{first}' (usage: kmux-ui <host> {first} ...)", file=sys.stderr)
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
    sub_args = rest[1:] + sub_flags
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
    elif sub in ('install-cli', 'install-ctl'):
        cmd_install_ctl(host)
    elif sub == 'install-mux':
        from_source = '--from-source' in sub_args
        extra = [a for a in sub_args if a != '--from-source']
        if extra:
            print(f'kmux-ui: usage: kmux-ui {host} install-mux [--from-source]', file=sys.stderr)
            sys.exit(2)
        cmd_install_mux(host, from_source=from_source)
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
