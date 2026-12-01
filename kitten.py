"""Unified Kitty kitten for kitty-mux.

Built-in actions:
  - Workspaces / shpool: pick, attach_workspace, new_workspace,
                         new_tab, new_local_tab, split, split_full, vsplit, hsplit,
                         close_pane, detach_workspace, reset_ssh
  - Navigation & UI:     nav, next_alert, hotkeys, toggle_bar, popup_shell,
                         save_session, reload_config
  - Extensibility:       Any unrecognized action is delegated to external plugins in
                         `~/.config/kitty/kitty_mux.d/*.py` via `handle_action(...)`.
"""

from __future__ import annotations

import base64
from contextlib import suppress
import ctypes
import importlib
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any

from kittens.tui.handler import result_handler
from kitty.boss import Boss
from kitty.constants import config_dir, version as KITTY_VERSION
from kitty.fast_data_types import (
    add_timer,
    current_focused_os_window_id,
    focus_os_window,
    get_os_window_size,
    remove_timer,
    wakeup_main_loop,
)
try:
    from kitty.fast_data_types import get_os_window_geometry
except ImportError:
    get_os_window_geometry = None  # Kitty <0.50 / Linux
from kitty.notifications import OnlyWhen
from kitty.utils import log_error

_PKG_PARENT = (
    os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    if '__file__' in globals()
    else config_dir
)
_PKG_DIR = os.path.join(_PKG_PARENT, 'kitty_mux')
if _PKG_PARENT not in sys.path:
    sys.path.insert(0, _PKG_PARENT)

from kitty_mux import config as mux_config
from kitty_mux import mux as shpool_mux
from kitty_mux import paths
from kitty_mux import plugins as mux_plugins
from kitty_mux import session_prefill as mux_session_prefill
from kitty_mux import state as shpool_state
from kitty_mux import telemetry
from kitty_mux import ws_sync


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


def _resolve_popup_conf() -> str:
    user_conf = os.path.join(config_dir, 'popup.conf')
    if os.path.exists(user_conf):
        return user_conf
    return os.path.join(_PKG_DIR, 'popup.conf')


KITTEN_BIN = _find_kitten()
PYTHON_BIN = (
    '/usr/bin/python3'
    if (sys.platform == 'darwin' and os.path.exists('/usr/bin/python3'))
    else (shutil.which('python3') or '/usr/bin/python3')
)
SHPOOL_SSH_SCRIPT = os.path.join(_PKG_DIR, 'ssh.py')
KMUX_SCRIPT = os.path.join(_PKG_DIR, 'kmux.py')
COPY_MODE_SCRIPT = os.path.join(_PKG_DIR, 'copy_mode.py')
HOTKEYS_PANEL_SCRIPT = os.path.join(_PKG_DIR, 'hotkeys_panel.py')

HOTKEYS_PANEL_LINES = 34
HOTKEYS_PANEL_COLUMNS = 118
DEFAULT_HOTKEYS_WIDTH_PT = 1044
DEFAULT_HOTKEYS_HEIGHT_PT = 662
SP_PANEL_LINES = 22
SP_PANEL_COLUMNS = 82
DEFAULT_SP_WIDTH_PT = 730
DEFAULT_SP_HEIGHT_PT = 435
TAB_FINDER_LINES = 16
TAB_FINDER_COLUMNS = 76
DEFAULT_TF_WIDTH_PT = 680
DEFAULT_TF_HEIGHT_PT = 330


class _CGPoint(ctypes.Structure):
    _fields_ = [('x', ctypes.c_double), ('y', ctypes.c_double)]


class _CGSize(ctypes.Structure):
    _fields_ = [('width', ctypes.c_double), ('height', ctypes.c_double)]


class _CGRect(ctypes.Structure):
    _fields_ = [('origin', _CGPoint), ('size', _CGSize)]


def _restore_focus_os_window(target_os_wid: int | None) -> None:
    if target_os_wid is None:
        return
    with suppress(Exception):
        focus_os_window(target_os_wid)

    def _recheck(_tid: int) -> None:
        with suppress(Exception):
            if current_focused_os_window_id() != target_os_wid:
                focus_os_window(target_os_wid)

    with suppress(Exception):
        add_timer(_recheck, 0.06, False)


def _stop_hotkeys_focus_watcher(boss: Boss) -> None:
    prev_tid = getattr(boss, '_hotkeys_focus_timer_id', None)
    if prev_tid is not None:
        with suppress(Exception):
            remove_timer(prev_tid)
        boss._hotkeys_focus_timer_id = None


def _start_hotkeys_focus_watcher(boss: Boss, visible_flag: str, target_os_wid: int | None) -> None:
    _stop_hotkeys_focus_watcher(boss)
    started_t = time.monotonic()

    def _tick(tid: int) -> None:
        if not os.path.exists(visible_flag):
            with suppress(Exception):
                remove_timer(tid)
            if getattr(boss, '_hotkeys_focus_timer_id', None) == tid:
                boss._hotkeys_focus_timer_id = None
            _restore_focus_os_window(target_os_wid)
            return
        if (time.monotonic() - started_t) > 600.0:
            with suppress(Exception):
                remove_timer(tid)
            if getattr(boss, '_hotkeys_focus_timer_id', None) == tid:
                boss._hotkeys_focus_timer_id = None

    boss._hotkeys_focus_timer_id = add_timer(_tick, 0.04, True)


def _send_panel_rc(
    rc_sock: str,
    cmd: str,
    payload: dict[str, Any] | None = None,
    no_response: bool = False,
) -> dict[str, Any] | None:
    if not rc_sock or not os.path.exists(rc_sock):
        return None
    req: dict[str, Any] = {'cmd': cmd, 'version': list(KITTY_VERSION[:3])}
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
            if no_response:
                return {'ok': True}
            buf = b''
            while b'\x1b\\' not in buf:
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
        start = buf.find(b'@kitty-cmd')
        if start == -1:
            return None
        end = buf.find(b'\x1b\\', start)
        if end == -1:
            return None
        return json.loads(buf[start + len(b'@kitty-cmd') : end].decode('utf-8'))
    except Exception:
        return None


def _get_display_info_for_point(cx: float, cy: float) -> tuple[float, float, float, float, float, str] | None:
    if sys.platform != 'darwin':
        return None
    try:
        cg = ctypes.CDLL('/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics')
        cg.CGGetOnlineDisplayList.argtypes = [
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_uint32),
        ]
        cg.CGGetOnlineDisplayList.restype = ctypes.c_int32
        cg.CGDisplayBounds.argtypes = [ctypes.c_uint32]
        cg.CGDisplayBounds.restype = _CGRect
        cg.CGDisplayPixelsWide.argtypes = [ctypes.c_uint32]
        cg.CGDisplayPixelsWide.restype = ctypes.c_size_t
        displays = (ctypes.c_uint32 * 16)()
        count = ctypes.c_uint32(0)
        if cg.CGGetOnlineDisplayList(16, displays, ctypes.byref(count)) != 0 or count.value == 0:
            return None
        chosen_id = displays[0]
        chosen_rect = cg.CGDisplayBounds(chosen_id)
        for i in range(count.value):
            did = displays[i]
            r = cg.CGDisplayBounds(did)
            if r.origin.x <= cx <= r.origin.x + r.size.width and r.origin.y <= cy <= r.origin.y + r.size.height:
                chosen_id = did
                chosen_rect = r
                break
        scale = 2.0
        if chosen_rect.size.width > 0:
            pw = cg.CGDisplayPixelsWide(chosen_id)
            if pw > 0:
                scale = float(pw) / float(chosen_rect.size.width)
        return (
            float(chosen_rect.origin.x),
            float(chosen_rect.origin.y),
            float(chosen_rect.size.width),
            float(chosen_rect.size.height),
            scale,
            '',
        )
    except Exception:
        return None


def _compute_centered_panel_placement(
    boss: Boss,
    panel_columns: int,
    panel_lines: int,
    default_w_pt: int,
    default_h_pt: int,
    window: Any = None,
) -> tuple[int | None, dict[str, Any]]:
    os_wid = current_focused_os_window_id() or None
    if not os_wid and window is not None:
        with suppress(Exception):
            w_id = getattr(window, 'id', None)
            if w_id is not None:
                for cand_tm in getattr(boss, 'all_tab_managers', ()):
                    for cand_tab in getattr(cand_tm, 'tabs', ()):
                        if any(getattr(w, 'id', None) == w_id for w in getattr(cand_tab, 'windows', ())):
                            os_wid = getattr(cand_tm, 'os_window_id', None)
                            break
                    if os_wid:
                        break
    if not os_wid:
        tm = boss.active_tab_manager
        os_wid = getattr(tm, 'os_window_id', None) if tm is not None else None
    if not os_wid or get_os_window_geometry is None:
        return (os_wid, {'edge': 'center-sized'})
    try:
        geom = get_os_window_geometry(os_wid)
        if not geom:
            return (os_wid, {'edge': 'center-sized'})
        sz = get_os_window_size(os_wid) or {}
        scale = float(sz.get('xscale') or 2.0)
        win_x = float(geom['left'])
        win_y = float(geom['top'])
        win_w = float(geom['width'])
        win_h = float(geom['height'])
        cell_w = float(sz.get('cell_width') or (9 * scale))
        cell_h = float(sz.get('cell_height') or (19 * scale))
        panel_w_px = int(round((panel_columns * cell_w) + 28 * scale))
        panel_h_px = int(round((panel_lines * cell_h) + 20 * scale))

        disp = _get_display_info_for_point(
            win_x / scale + (win_w / scale) / 2.0,
            win_y / scale + (win_h / scale) / 2.0,
        )
        if disp is None:
            return (os_wid, {'edge': 'center-sized'})
        dx, dy, dw, dh, dscale, out_name = disp
        win_x_px = (win_x - dx) * dscale
        win_y_px = (win_y - dy) * dscale
        win_w_px = win_w * dscale
        win_h_px = win_h * dscale
        if win_w > dw * 1.1:
            win_x_px = win_x - dx * dscale
            win_y_px = win_y - dy * dscale
            win_w_px = win_w
            win_h_px = win_h
        margin_left = max(0, int(round(win_x_px + (win_w_px - panel_w_px) / 2.0)))
        margin_top = max(0, int(round(win_y_px + (win_h_px - panel_h_px) / 2.0)))
        return (
            os_wid,
            {
                'edge': 'none',
                'margin_left': margin_left,
                'margin_top': margin_top,
                'output_name': out_name,
            },
        )
    except Exception:
        return (os_wid, {'edge': 'center-sized'})


def main(args: list[str]) -> str:
    return ''


def _collect_open_sessions_for_host(boss: Boss, host: str) -> set[str]:
    sessions: set[str] = set()
    for w in boss.all_windows:
        ctx = shpool_state.detect_remote_context(w)
        if ctx['host'] == host and ctx['session']:
            sessions.add(ctx['session'])
    return sessions


def _launch_remote_shpool(
    boss: Boss,
    host: str,
    session: str,
    cwd: str | None,
    launch_type: str,
    location: str | None = None,
    ws_id: str | None = None,
    ws_name: str | None = None,
    client_id: str | None = None,
) -> None:
    from kitty_mux import manifest, registry, ssh_util, zmx

    valid_host = ssh_util.LOCAL_HOST_ALIAS if ssh_util.is_local_host(host) else ssh_util.validate_host(host)
    valid_sess = zmx.validate_session_name(session)
    with suppress(Exception):
        from kitty_mux import ctl_server
        ctl_server.ensure_host_server(boss, valid_host)

    sname = shpool_state.make_kitty_session_name(valid_host, ws_id) if ws_id else None
    launch_args = manifest.build_managed_pane_launch_args(
        valid_host,
        valid_sess,
        cwd=cwd or '',
        ws_id=ws_id or '',
        ws_name=ws_name or '',
        client_id=client_id or '',
        launch_type=launch_type,
        location=location,
        add_to_session=sname,
    )
    try:
        from kitty.launch import launch as kitty_launch, parse_launch_args
    except ImportError:
        new_win = boss.launch(*launch_args)
    else:
        spec = parse_launch_args(launch_args)
        new_win = kitty_launch(boss, spec.opts, spec.args)
    if new_win is not None:
        wid = getattr(new_win, 'id', None)
        if wid is not None:
            registry.register_pane(
                wid,
                host=valid_host,
                session=valid_sess,
                ws_id=ws_id or '',
                ws_name=ws_name or '',
                is_placeholder=False,
            )
        if sname and (getattr(new_win, 'created_in_session_name', None) or '') != sname:
            with suppress(Exception):
                new_win.created_in_session_name = sname


def _notify(boss: Boss, target_window_id: int, title: str, body: str) -> None:
    target = boss.window_id_map.get(target_window_id) or boss.active_window
    if target is None:
        return
    with suppress(Exception):
        nc = boss.notification_manager.create_notification_cmd()
        nc.title = title
        nc.body = body
        nc.only_when = OnlyWhen.always
        boss.notification_manager.notify_with_command(nc, target.id)


def _open_sp_panel(
    boss: Boss,
    window: Any = None,
    *,
    panel_mode: str = 'tree',
    pick_host: str = '',
    tabs_snapshot: list[dict[str, Any]] | None = None,
) -> None:
    """Open, toggle, or switch mode on the single persistent kmux floating panel.

    Shared by `pick` (`Cmd+S`, panel_mode='tree') and `find_tab` (`Cmd+P`, panel_mode='tabs').
    """
    is_tabs = panel_mode == 'tabs'
    registry_file = ''
    registry_token = ''
    with suppress(Exception):
        from kitty_mux import registry
        registry.flush_registry_snapshot(force=True)
        registry_file = registry.get_registry_snapshot_path()
        registry_token = registry.get_session_token()
    popup_conf = _resolve_popup_conf()

    kpid = os.getpid()
    kitty_sock = getattr(boss, 'listening_on', '') or ''
    if not kitty_sock:
        xdg_rt = os.environ.get('XDG_RUNTIME_DIR', '')
        candidates = [f'/tmp/kitty-{kpid}']
        if xdg_rt:
            candidates.extend([f'{xdg_rt}/kitty-{kpid}', f'{xdg_rt}/kitty'])
        for cand_sock in candidates:
            if os.path.exists(cand_sock):
                kitty_sock = f'unix:{cand_sock}'
                break

    if kitty_sock:
        paths.ensure_state_dir()
        panel_group = f'kitty-sp-panel-{kpid}'
        sp_paths = paths.panel_paths('sp', kpid)
        pid_file = sp_paths['pid']
        rc_sock = sp_paths['rc_sock']
        visible_flag = sp_paths['visible']
        host_file = sp_paths['host']
        tabs_file = sp_paths['tabs']

        panel_pid = None
        if os.path.exists(pid_file):
            try:
                with open(pid_file, encoding='utf-8') as f:
                    cand_pid = int(f.read().strip())
                os.kill(cand_pid, 0)
                if os.path.getmtime(KMUX_SCRIPT) > os.path.getmtime(pid_file):
                    with suppress(OSError):
                        os.kill(cand_pid, signal.SIGTERM)
                    deadline = time.monotonic() + 0.5
                    while time.monotonic() < deadline:
                        try:
                            os.kill(cand_pid, 0)
                            time.sleep(0.03)
                        except OSError:
                            break
                    time.sleep(0.05)
                    with suppress(OSError):
                        os.unlink(pid_file)
                else:
                    panel_pid = cand_pid
            except (OSError, ValueError):
                with suppress(OSError):
                    os.unlink(pid_file)

        panel_cols = TAB_FINDER_COLUMNS if is_tabs else SP_PANEL_COLUMNS
        panel_lines = TAB_FINDER_LINES if is_tabs else SP_PANEL_LINES
        def_w = DEFAULT_TF_WIDTH_PT if is_tabs else DEFAULT_SP_WIDTH_PT
        def_h = DEFAULT_TF_HEIGHT_PT if is_tabs else DEFAULT_SP_HEIGHT_PT

        os_wid, placement = _compute_centered_panel_placement(
            boss,
            panel_cols,
            panel_lines,
            def_w,
            def_h,
            window=window,
        )
        os_wid_str = str(os_wid or '')
        vis_token = f'{os_wid_str}:tabs' if is_tabs else os_wid_str

        def _write_panel_payload() -> None:
            if is_tabs:
                tmp_tf = tabs_file + '.tmp'
                with suppress(OSError):
                    with open(tmp_tf, 'w', encoding='utf-8') as tf:
                        json.dump(tabs_snapshot or [], tf, separators=(',', ':'))
                    os.replace(tmp_tf, tabs_file)
                with suppress(OSError):
                    with open(host_file, 'w', encoding='utf-8') as f:
                        f.write('__TABS__')
            else:
                with suppress(OSError):
                    with open(host_file, 'w', encoding='utf-8') as f:
                        f.write(pick_host or '')

        def _start_sp_focus_watcher() -> None:
            prev_tid = getattr(boss, '_sp_focus_timer_id', None)
            if prev_tid is not None:
                with suppress(Exception):
                    remove_timer(prev_tid)
                boss._sp_focus_timer_id = None
            started_t = time.monotonic()

            def _sp_focus_tick(tid: int) -> None:
                if not os.path.exists(visible_flag):
                    with suppress(Exception):
                        remove_timer(tid)
                    if getattr(boss, '_sp_focus_timer_id', None) == tid:
                        boss._sp_focus_timer_id = None
                    _restore_focus_os_window(os_wid)
                    return
                try:
                    with open(visible_flag, encoding='utf-8') as f:
                        state_txt = f.read().strip()
                except OSError:
                    state_txt = ''
                if state_txt == 'opened':
                    with suppress(Exception):
                        remove_timer(tid)
                    if getattr(boss, '_sp_focus_timer_id', None) == tid:
                        boss._sp_focus_timer_id = None
                    with suppress(OSError):
                        os.unlink(visible_flag)
                    return
                if (time.monotonic() - started_t) > 600.0:
                    with suppress(Exception):
                        remove_timer(tid)
                    if getattr(boss, '_sp_focus_timer_id', None) == tid:
                        boss._sp_focus_timer_id = None

            boss._sp_focus_timer_id = add_timer(_sp_focus_tick, 0.04, True)

        use_persistent = sys.platform == 'darwin'

        if not use_persistent and panel_pid is not None:
            prev_tid = getattr(boss, '_sp_focus_timer_id', None)
            if prev_tid is not None:
                with suppress(Exception):
                    remove_timer(prev_tid)
                boss._sp_focus_timer_id = None
            with suppress(OSError):
                os.kill(panel_pid, signal.SIGTERM)
            for p in (pid_file, visible_flag):
                with suppress(OSError):
                    if os.path.exists(p):
                        os.unlink(p)
            _restore_focus_os_window(os_wid)
            return

        if use_persistent and panel_pid is not None and os.path.exists(rc_sock):
            if os.path.exists(visible_flag):
                shown_tok = ''
                with suppress(OSError):
                    with open(visible_flag, encoding='utf-8') as f:
                        shown_tok = f.read().strip()
                if shown_tok == vis_token:
                    prev_tid = getattr(boss, '_sp_focus_timer_id', None)
                    if prev_tid is not None:
                        with suppress(Exception):
                            remove_timer(prev_tid)
                        boss._sp_focus_timer_id = None
                    _send_panel_rc(rc_sock, 'resize-os-window', {'action': 'hide'}, no_response=False)
                    with suppress(OSError):
                        os.unlink(visible_flag)
                    _restore_focus_os_window(os_wid)
                    return

            _write_panel_payload()

            os_panel_opts = [
                f"edge={placement.get('edge', 'none')}",
                'layer=overlay',
                'focus-policy=exclusive',
                f'lines={panel_lines}',
                f'columns={panel_cols}',
            ]
            if placement.get('edge') == 'none':
                os_panel_opts.extend([
                    f"margin-left={int(placement.get('margin_left', 0))}",
                    f"margin-top={int(placement.get('margin_top', 0))}",
                    'margin-right=0',
                    'margin-bottom=0',
                ])
                if placement.get('output_name'):
                    os_panel_opts.append(f"output-name={placement['output_name']}")

            r1 = _send_panel_rc(
                rc_sock,
                'resize-os-window',
                {'action': 'os-panel', 'incremental': True, 'os_panel': os_panel_opts},
            )
            r2 = _send_panel_rc(rc_sock, 'resize-os-window', {'action': 'show'})
            if r1 and r1.get('ok') and r2 and r2.get('ok'):
                with suppress(OSError):
                    with open(visible_flag, 'w', encoding='utf-8') as f:
                        f.write(vis_token)
                _start_sp_focus_watcher()
                with suppress(OSError):
                    os.kill(panel_pid, signal.SIGUSR1)
                return

        if panel_pid is not None and not os.path.exists(rc_sock):
            with suppress(OSError):
                os.kill(panel_pid, signal.SIGTERM)
            with suppress(OSError):
                os.unlink(pid_file)
        with suppress(OSError):
            if os.path.exists(rc_sock):
                os.unlink(rc_sock)
        _write_panel_payload()
        with suppress(OSError):
            with open(visible_flag, 'w', encoding='utf-8') as f:
                f.write(vis_token)
        _start_sp_focus_watcher()

        cmd = [KITTEN_BIN, 'panel']
        if use_persistent:
            cmd.extend(['--single-instance', f'--instance-group={panel_group}', '--toggle-visibility'])
        cmd.extend([
            f"--edge={placement.get('edge', 'none')}",
            '--layer=overlay',
            '--focus-policy=exclusive',
            f'--lines={panel_lines}',
            f'--columns={panel_cols}',
        ])
        if use_persistent:
            cmd.append(f'--listen-on=unix:{rc_sock}')
        if os.path.exists(popup_conf):
            cmd.extend(['-c', popup_conf])
        if placement.get('edge') == 'none':
            cmd.extend([
                f"--margin-left={int(placement.get('margin_left', 0))}",
                f"--margin-top={int(placement.get('margin_top', 0))}",
                '--margin-right=0',
                '--margin-bottom=0',
            ])
            if placement.get('output_name'):
                cmd.append(f"--output-name={placement['output_name']}")
        cmd.extend([
            PYTHON_BIN,
            KMUX_SCRIPT,
            '--os-window',
            '--kitty-to',
            kitty_sock,
            '--parent-kitty-pid',
            str(kpid),
            '--pid-file',
            pid_file,
            '--visible-flag',
            visible_flag,
            '--rc-sock',
            rc_sock if use_persistent else '',
            '--host-file',
            host_file,
            '--tabs-file',
            tabs_file,
            '--registry-file',
            registry_file,
            '--registry-token',
            registry_token,
        ])
        if not is_tabs and pick_host:
            cmd.append(pick_host)
        try:
            subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return
        except Exception as err:
            log_error(f'kitty_mux kmux popup failed: {err}')

    # Fallback when remote control socket is unavailable
    launch_args = [
        '--type=overlay',
        '--title=Goto Tab' if is_tabs else '--title=Workspaces',
        '--allow-remote-control',
        PYTHON_BIN,
        KMUX_SCRIPT,
        '--os-window',
        '--registry-file',
        registry_file,
        '--registry-token',
        registry_token,
    ]
    if is_tabs:
        paths.ensure_state_dir()
        fb_paths = paths.panel_paths('sp', kpid)
        fb_host = fb_paths['host']
        fb_tabs = fb_paths['tabs']
        with suppress(OSError):
            with open(fb_tabs, 'w', encoding='utf-8') as tf:
                json.dump(tabs_snapshot or [], tf, separators=(',', ':'))
            with open(fb_host, 'w', encoding='utf-8') as hf:
                hf.write('__TABS__')
        launch_args.extend(['--host-file', fb_host, '--tabs-file', fb_tabs])
    elif pick_host:
        launch_args.append(pick_host)
    boss.launch(*launch_args)


@result_handler(no_ui=True)
def handle_result(args: list[str], answer: str, target_window_id: int, boss: Boss) -> None:
    action = args[1] if len(args) > 1 else 'vsplit'
    window = boss.window_id_map.get(target_window_id) or boss.active_window
    tab = boss.active_tab

    if action == 'hotkeys':
        paths.ensure_state_dir()
        kpid = os.getpid()
        panel_group = f'kitty-hotkeys-panel-{kpid}'
        hk_paths = paths.panel_paths('hotkeys', kpid)
        pid_file = hk_paths['pid']
        rc_sock = hk_paths['rc_sock']
        visible_flag = hk_paths['visible']
        popup_conf = _resolve_popup_conf()

        panel_pid: int | None = None
        if os.path.exists(pid_file):
            try:
                with open(pid_file, encoding='utf-8') as f:
                    cand_pid = int(f.read().strip())
                os.kill(cand_pid, 0)
                if os.path.getmtime(HOTKEYS_PANEL_SCRIPT) > os.path.getmtime(pid_file):
                    with suppress(OSError):
                        os.kill(cand_pid, signal.SIGTERM)
                    with suppress(OSError):
                        os.unlink(pid_file)
                else:
                    panel_pid = cand_pid
            except (OSError, ValueError):
                with suppress(OSError):
                    os.unlink(pid_file)

        os_wid, placement = _compute_centered_panel_placement(
            boss,
            HOTKEYS_PANEL_COLUMNS,
            HOTKEYS_PANEL_LINES,
            DEFAULT_HOTKEYS_WIDTH_PT,
            DEFAULT_HOTKEYS_HEIGHT_PT,
        )
        os_wid_str = str(os_wid or '')
        use_persistent = sys.platform == 'darwin'

        if not use_persistent and panel_pid is not None:
            _stop_hotkeys_focus_watcher(boss)
            with suppress(OSError):
                os.kill(panel_pid, signal.SIGTERM)
            for p in (pid_file, visible_flag):
                with suppress(OSError):
                    if os.path.exists(p):
                        os.unlink(p)
            _restore_focus_os_window(os_wid)
            return

        if use_persistent and panel_pid is not None and os.path.exists(rc_sock):
            if os.path.exists(visible_flag):
                shown_wid = ''
                with suppress(OSError):
                    with open(visible_flag, encoding='utf-8') as f:
                        shown_wid = f.read().strip()
                if shown_wid == os_wid_str:
                    _stop_hotkeys_focus_watcher(boss)
                    _send_panel_rc(rc_sock, 'resize-os-window', {'action': 'hide'}, no_response=False)
                    with suppress(OSError):
                        os.unlink(visible_flag)
                    _restore_focus_os_window(os_wid)
                    return

            os_panel_opts = [
                f"edge={placement.get('edge', 'none')}",
                'layer=overlay',
                'focus-policy=exclusive',
                f'lines={HOTKEYS_PANEL_LINES}',
                f'columns={HOTKEYS_PANEL_COLUMNS}',
            ]
            if placement.get('edge') == 'none':
                os_panel_opts.extend([
                    f"margin-left={int(placement.get('margin_left', 0))}",
                    f"margin-top={int(placement.get('margin_top', 0))}",
                    'margin-right=0',
                    'margin-bottom=0',
                ])
                if placement.get('output_name'):
                    os_panel_opts.append(f"output-name={placement['output_name']}")

            r1 = _send_panel_rc(
                rc_sock,
                'resize-os-window',
                {'action': 'os-panel', 'incremental': True, 'os_panel': os_panel_opts},
            )
            r2 = _send_panel_rc(rc_sock, 'resize-os-window', {'action': 'show'})
            if r1 and r1.get('ok') and r2 and r2.get('ok'):
                with suppress(OSError):
                    with open(visible_flag, 'w', encoding='utf-8') as f:
                        f.write(os_wid_str)
                _start_hotkeys_focus_watcher(boss, visible_flag, os_wid)
                with suppress(OSError):
                    os.kill(panel_pid, signal.SIGUSR1)
                return

        if panel_pid is not None and not os.path.exists(rc_sock):
            with suppress(OSError):
                os.kill(panel_pid, signal.SIGTERM)
            with suppress(OSError):
                os.unlink(pid_file)
        with suppress(OSError):
            if os.path.exists(rc_sock):
                os.unlink(rc_sock)
        with suppress(OSError):
            with open(visible_flag, 'w', encoding='utf-8') as f:
                f.write(os_wid_str)
        _start_hotkeys_focus_watcher(boss, visible_flag, os_wid)

        cmd = [KITTEN_BIN, 'panel']
        if use_persistent:
            cmd.extend(['--single-instance', f'--instance-group={panel_group}', '--toggle-visibility'])
        cmd.extend([
            f"--edge={placement.get('edge', 'none')}",
            '--layer=overlay',
            '--focus-policy=exclusive',
            f'--lines={HOTKEYS_PANEL_LINES}',
            f'--columns={HOTKEYS_PANEL_COLUMNS}',
        ])
        if os.path.exists(popup_conf):
            cmd.extend(['-c', popup_conf])
        if use_persistent:
            cmd.append(f'--listen-on=unix:{rc_sock}')
        if placement.get('edge') == 'none':
            cmd.extend([
                f"--margin-left={int(placement.get('margin_left', 0))}",
                f"--margin-top={int(placement.get('margin_top', 0))}",
                '--margin-right=0',
                '--margin-bottom=0',
            ])
            if placement.get('output_name'):
                cmd.append(f"--output-name={placement['output_name']}")
        cmd.extend([
            PYTHON_BIN,
            HOTKEYS_PANEL_SCRIPT,
            os.path.join(config_dir, 'kitty.conf'),
            pid_file,
            rc_sock if use_persistent else '',
            visible_flag,
            str(kpid),
        ])
        try:
            subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return
        except Exception as err:
            log_error(f'kitty_mux hotkeys popup failed: {err}')
        boss.launch('--type=overlay', '--title=Kitty Hotkeys', PYTHON_BIN, HOTKEYS_PANEL_SCRIPT)
        return

    if action == 'reload_config':
        with suppress(Exception):
            mux_config.reload_config()
        # Reload modules in dependency order with per-module error logging (B1-5 / C-3).
        # State containers in registry/mainthread migrate across importlib.reload.
        # Do NOT reload telemetry or session_prefill (they own background threads/state).
        for _mod_name in (
            'kitty_mux.config',
            'kitty_mux.json_store',
            'kitty_mux.ssh_util',
            'kitty_mux.zmx',
            'kitty_mux.mainthread',
            'kitty_mux.registry',
            'kitty_mux.remote_context',
            'kitty_mux.manifest',
            'kitty_mux.state',
            'kitty_mux.mux',
            'kitty_mux.open_url',
            'kitty_mux.plugins',
            'kitty_mux.tab_bar_helper',
            'kitty_mux.tab_bar',
        ):
            if _mod_name in sys.modules:
                try:
                    importlib.reload(sys.modules[_mod_name])
                except Exception as err:
                    log_error(f'kitty_mux reload {_mod_name} failed: {err}')
        with suppress(Exception):
            from kitty_mux import ssh_util as _su
            _su.clear_ssh_bin_cache()
            telemetry.SSH_BIN = _su.get_ssh_bin(force=True)
        try:
            from kitty_mux import open_url as mux_open_url
            mux_open_url.install_open_url_hook(boss)
        except Exception as err:
            log_error(f'kitty_mux reload open_url hook failed: {err}')
        try:
            mux_plugins.reload_plugins(boss)
        except Exception as err:
            log_error(f'kitty_mux reload plugins failed: {err}')
        with suppress(Exception):
            from kitty.tab_bar import clear_caches as clear_tab_bar_caches
            clear_tab_bar_caches()
        boss.load_config_file()
        from kitty_mux import registry as _reg
        for tm in boss.all_tab_managers:
            local_session_name = ''
            for t in getattr(tm, 'tabs', ()):
                for w in getattr(t, 'windows', ()):
                    if getattr(w, 'destroyed', False):
                        continue
                    ident = _reg.resolve_pane_identity(w) or {}
                    if not (ident.get('host') and ident.get('ws_id')):
                        cur_sn = (getattr(w, 'created_in_session_name', None) or '').strip()
                        if cur_sn and not local_session_name:
                            local_session_name = cur_sn
            for t in getattr(tm, 'tabs', ()):
                for w in getattr(t, 'windows', ()):
                    if getattr(w, 'destroyed', False):
                        continue
                    ident = _reg.resolve_pane_identity(w) or {}
                    is_ws = bool(ident.get('host') and ident.get('ws_id'))
                    if not (getattr(w, 'created_in_session_name', None) or '').strip():
                        p_sname = shpool_state.window_session_name(w) if is_ws else local_session_name
                        if p_sname:
                            with suppress(Exception):
                                w.created_in_session_name = p_sname
            with suppress(Exception):
                tm.mark_tab_bar_dirty()
        with suppress(Exception):
            shpool_state.sync_tab_bar_filter(boss)
        with suppress(Exception):
            from kitty_mux import ctl_server
            ctl_server.sync_servers_for_boss(boss)
        return

    if action == 'save_session':
        mux_session_prefill.save_session_action(boss, target_window_id)
        return

    if action == 'reconnect_host':
        win = window or boss.active_window
        ctx = shpool_state.detect_remote_context(win)
        ws_meta = shpool_state.get_workspace_for_window(win) if win is not None else None
        host = (args[2].strip() if len(args) > 2 and args[2].strip() else '') or (
            (ws_meta.get('host') if ws_meta else None) or ctx.get('host') or ''
        )
        if host and not shpool_state.is_local_host(host):
            mux_plugins.trigger_reconnect_host(boss, host, win)
        else:
            _notify(boss, target_window_id, 'Reconnect Host', 'Active pane is not a remote host')
        return

    if action == 'reset_ssh':
        from kitty_mux import mainthread
        with suppress(Exception):
            boss.close_shared_ssh_connections()
        hosts = set()
        for w in boss.all_windows:
            ctx = telemetry.detect_remote_context(w)
            if ctx['host'] and not telemetry.is_local_host(ctx['host']):
                hosts.add(ctx['host'])

        def _on_reset_done(closed: Any, err: BaseException | None) -> None:
            if err is not None:
                _notify(boss, target_window_id, 'SSH ControlMaster reset failed', str(err))
            else:
                summary = ', '.join(closed) if closed else 'no active sockets'
                _notify(boss, target_window_id, 'SSH ControlMaster reset', f'Cleared: {summary}')
            for tm in boss.all_tab_managers:
                with suppress(Exception):
                    tm.mark_tab_bar_dirty()
            with suppress(Exception):
                shpool_state.sync_tab_bar_filter(boss)
            with suppress(Exception):
                from kitty_mux import ctl_server
                ctl_server.sync_servers_for_boss(boss)

        mainthread.run_async(
            lambda: telemetry.reset_ssh_control_masters(hosts, include_all_config_hosts=True),
            _on_reset_done,
            name='kitty-mux-reset-ssh',
        )
        return

    if action == 'toggle_bar':
        try:
            tm = boss.active_tab_manager
            if tm is None:
                return
            active_tab = getattr(tm, 'active_tab', None) or tab
            new_hidden = not bool(getattr(tm, 'tab_bar_hidden', False))
            if active_tab is not None and getattr(active_tab, 'id', None) is not None:
                auto_hidden = any(
                    telemetry.is_window_auto_hide_bar(w)
                    for w in (getattr(active_tab, 'windows', None) or ())
                )
                telemetry.set_tab_bar_override(
                    active_tab.id, None if new_hidden == auto_hidden else new_hidden
                )
            telemetry.apply_tab_bar_visibility_for_tm(tm, new_hidden)
        except Exception as err:
            log_error(f'kitty_mux toggle_bar failed: {err}')
        return

    if action in ('nav', 'swap_pane'):
        raw_dir = args[2] if len(args) > 2 else 'left'
        direction = {'up': 'top', 'down': 'bottom'}.get(raw_dir, raw_dir)
        if tab is not None:
            if action == 'nav':
                cur_name = getattr(tab, '_current_layout_name', '') or getattr(
                    getattr(tab, 'current_layout', None), 'name', ''
                )
                if cur_name == 'stack':
                    with suppress(Exception):
                        tab.goto_layout('splits')
                with suppress(Exception):
                    tab.neighboring_window(direction)
            else:
                with suppress(Exception):
                    tab.move_window(direction)
        return

    if action == 'next_alert':
        tm = boss.active_tab_manager
        if tm is None:
            return
        tabs = list(getattr(tm, 'tabs', ()))
        if not tabs:
            return
        cur_idx = getattr(tm, 'active_tab_idx', 0)
        cur_tab = getattr(tm, 'active_tab', None)
        ow_id = getattr(tm, 'os_window_id', None)
        n = len(tabs)

        def _jump_to(cand_tab: Any, cand_win: Any) -> None:
            if cur_tab is not None and cur_tab is not cand_tab and ow_id is not None:
                cur_sn = shpool_state.tab_session_name(cur_tab)
                cand_sn = shpool_state.tab_session_name(cand_tab)
                if cur_sn != cand_sn:
                    shpool_state.record_session_active_tab(
                        ow_id, cur_sn or '__local__', getattr(cur_tab, 'id', None)
                    )
            tm.set_active_tab(cand_tab)
            with suppress(Exception):
                cand_tab.set_active_window(cand_win)
            with suppress(Exception):
                shpool_state.sync_tab_bar_filter(boss)
            with suppress(Exception):
                tm.mark_tab_bar_dirty()

        # Classify each tab into high-priority vs low-priority (matching tmux-notify cycle tiers):
        #   High: bells, unread notifications, done/needs_input/error agents,
        #         pin_badge in ('0m', 'now'), or notify_priority == 'high'
        #   Low:  running agents, numeric pin_badge (pending items), non-empty tab_badge,
        #         or notify_priority == 'low'
        #   Suppressed: notify_suppress == '1' or notify_priority == 'none'
        _badge_num_re = re.compile(r'^[1-9][0-9]*$')
        _title_badge_re = re.compile(r'(?:·|\()([1-9][0-9]*[a-z]*|0m|now)\)?$')

        def _classify_tab(cand_tab: Any) -> tuple[Any, Any]:
            high_w = None
            low_w = None
            tbmod = sys.modules.get('kitty_mux.tab_bar')
            t_title = (getattr(cand_tab, 'name', '') or getattr(cand_tab, 'title', '') or '').strip()
            for w in getattr(cand_tab, 'windows', ()):
                if getattr(w, 'destroyed', False):
                    continue
                uv = getattr(w, 'user_vars', None) or {}
                nprio = (uv.get('notify_priority') or '').strip().lower()
                if (uv.get('notify_suppress') or '').strip() == '1' or nprio == 'none':
                    continue
                if tbmod is not None and hasattr(tbmod, '_effective_agent_status'):
                    st = (tbmod._effective_agent_status(w) or '').strip()
                else:
                    st = (uv.get('agent_status') or '').strip()
                in_grace = telemetry.is_window_in_shpool_attach_grace(w)
                pbadge = (uv.get('pin_badge') or '').strip()
                if not pbadge:
                    w_title = (getattr(w, 'title', '') or '').strip() or t_title
                    m_tb = _title_badge_re.search(w_title)
                    if m_tb:
                        pbadge = m_tb.group(1)
                tbadge = (uv.get('tab_badge') or '').strip()

                is_high = False
                is_low = False
                if not in_grace and st != 'running':
                    if (
                        getattr(w, 'needs_attention', False)
                        or telemetry.get_notification(w.id) is not None
                        or st in ('done', 'needs_input', 'error')
                    ):
                        is_high = True
                if pbadge in ('0m', 'now') or nprio == 'high':
                    is_high = True
                if (
                    st == 'running'
                    or bool(_badge_num_re.match(pbadge))
                    or bool(tbadge)
                    or nprio == 'low'
                ):
                    is_low = True

                if is_high and high_w is None:
                    high_w = w
                if is_low and low_w is None:
                    low_w = w
            return (high_w, low_w)

        # Pass 1: high-priority alerts
        for offset in range(1, n + 1):
            cand = tabs[(cur_idx + offset) % n]
            hw, _lw = _classify_tab(cand)
            if hw is not None:
                _jump_to(cand, hw)
                return

        # Pass 2: low-priority (pending item badges, countdowns, running agents)
        for offset in range(1, n + 1):
            cand = tabs[(cur_idx + offset) % n]
            _hw, lw = _classify_tab(cand)
            if lw is not None:
                _jump_to(cand, lw)
                return

        _notify(boss, target_window_id, 'Kitty', 'No active alerts, pending items, or running agents')
        return

    if action == 'toggle_notify_mode':
        cur_tab = (window.tabref() if (window is not None and hasattr(window, 'tabref')) else None) or tab
        if cur_tab is None:
            return
        live_ws = [w for w in getattr(cur_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
        if not live_ws:
            return
        # Detect current mode across tab windows: regular -> muted -> always (yellow) -> regular
        is_muted = any(((getattr(w, 'user_vars', None) or {}).get('notify_suppress') or '').strip() == '1' for w in live_ws)
        is_always = any(((getattr(w, 'user_vars', None) or {}).get('notify_priority') or '').strip().lower() in ('low', 'high') for w in live_ws)
        if not is_muted and not is_always:
            next_mode = 'muted'
        elif is_muted:
            next_mode = 'always'
        else:
            next_mode = 'regular'

        for w in live_ws:
            uv = getattr(w, 'user_vars', None)
            if not isinstance(uv, dict):
                continue
            if next_mode == 'muted':
                uv['notify_suppress'] = '1'
                uv.pop('notify_priority', None)
            elif next_mode == 'always':
                uv.pop('notify_suppress', None)
                uv['notify_priority'] = 'low'
            else:
                uv.pop('notify_suppress', None)
                uv.pop('notify_priority', None)

        tm_cur = boss.active_tab_manager
        if tm_cur is not None:
            with suppress(Exception):
                tm_cur.mark_tab_bar_dirty()
        label_map = {
            'muted': 'Muted (suppressed)',
            'always': 'Always alerted (yellow)',
            'regular': 'Regular',
        }
        _notify(boss, target_window_id, 'Tab Notifications', label_map[next_mode])
        return

    if action == 'link_picker':
        win = window or boss.active_window
        ctx = shpool_state.detect_remote_context(win)
        ws_meta = shpool_state.get_workspace_for_window(win) if win is not None else None
        host = (ws_meta.get('host') if ws_meta else None) or ctx.get('host') or 'local'
        sess = (ctx.get('session') or '').strip()
        cwd = (ctx.get('cwd') or '').strip()
        if not cwd and sess and host and host != 'local':
            with suppress(Exception):
                tbmod = sys.modules.get('kitty_mux.tab_bar')
                if tbmod is not None and hasattr(tbmod, 'get_cached_session_cwds'):
                    cwd = (tbmod.get_cached_session_cwds(host).get(sess) or '').strip()
            if not cwd:
                with suppress(Exception):
                    tmet = telemetry.get_host_telemetry(host)
                    if isinstance(tmet, dict) and isinstance(tmet.get('session_cwds'), dict):
                        cwd = (tmet['session_cwds'].get(sess) or '').strip()

        cmd_tmpl = mux_config.resolve_link_picker_command(host)
        if not cmd_tmpl:
            if mux_config.get_link_picker_fallback() == 'hints':
                with suppress(Exception):
                    boss.kitten('hints')
            return

        # Expand leading `~/` on the command template to `$HOME/` so remote shells resolve it cleanly
        eff_cmd = re.sub(r'(^|\s)~/', r'\1$HOME/', cmd_tmpl)
        # P1-4: Single-pass template substitution so values containing `{host}`/`{cwd}` are never re-expanded.
        lp_vals = {
            'session': shlex.quote(sess),
            'cwd': shlex.quote(cwd or '.'),
            'host': shlex.quote(host),
        }
        eff_cmd = re.sub(r'\{(session|cwd|host)\}', lambda m: lp_vals[m.group(1)], eff_cmd)

        if shpool_state.is_local_host(host):
            local_script = (
                'export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"; '
                f'export KMUX_MANAGED=1 ZMX_SESSION={shlex.quote(sess)}; '
                f'{eff_cmd}'
            )
            with suppress(Exception):
                subprocess.Popen(
                    ['sh', '-c', local_script],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            return

        remote_script = (
            'export PATH="$HOME/.local/bin:/usr/local/bin:$PATH"; '
            'export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"; '
            'export KMUX_CTL_SOCK="${KMUX_CTL_SOCK:-$XDG_RUNTIME_DIR/kmux-ctl.sock}"; '
            f'export KMUX_MANAGED=1 ZMX_SESSION={shlex.quote(sess)}; '
            f'{eff_cmd}'
        )
        from kitty_mux import ssh_util
        with suppress(Exception):
            ssh_cmd = ssh_util.ssh_argv(
                host,
                remote_script,
                stdin_null=True,
                disable_tty=True,
                batch_mode=True,
                connect_timeout=4,
            )
            subprocess.Popen(
                ssh_cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        return

    if action == 'popup_shell':
        from kitty_mux import manifest, ssh_util
        ctx = telemetry.detect_remote_context(window)
        if not ctx['host'] or telemetry.is_local_host(ctx['host']) or not ssh_util.is_valid_host(ctx['host']):
            boss.launch('--type=overlay', '--cwd=current')
            return
        host = ssh_util.validate_host(ctx['host'])
        clean_cwd = manifest.sanitize_cwd(ctx['cwd'])
        launch_args = ['--type=overlay', PYTHON_BIN, SHPOOL_SSH_SCRIPT, '--auto']
        if clean_cwd:
            launch_args.append(f'--dir={clean_cwd}')
        launch_args.extend(['--', host])
        boss.launch(*launch_args)
        return

    if action == 'pick':
        os_wid_cur = getattr(boss.active_tab_manager, 'os_window_id', None)
        ws_meta = shpool_state.get_active_workspace_for_os_window(boss, os_wid_cur)
        if ws_meta is None and os_wid_cur is not None:
            in_win = shpool_state.get_workspaces_in_os_window(os_wid_cur)
            if len(in_win) == 1:
                ws_meta = in_win[0]
        ctx = shpool_state.detect_remote_context(window)
        pick_host = (ws_meta.get('host') if ws_meta else None) or ctx['host'] or ''
        _open_sp_panel(boss, window, panel_mode='tree', pick_host=pick_host)
        return

    def _resolve_target_os_wid(raw_target: str | None) -> int | None:
        tok = (raw_target or '').strip().lower()
        if tok == 'new':
            return None
        if tok.isdigit():
            wid = int(tok)
            if wid in boss.os_window_map:
                return wid
        cur = shpool_state.os_window_id_for_window(window) or getattr(boss.active_tab_manager, 'os_window_id', None)
        if cur is not None and cur in boss.os_window_map:
            return cur
        return None

    if action == 'switch_session':
        if len(args) < 4:
            return
        raw_wid, sname = args[2], args[3]
        if not raw_wid.isdigit():
            return
        os_wid_t = int(raw_wid)
        tm_t = boss.os_window_map.get(os_wid_t)
        if tm_t is None:
            return
        in_win_t = shpool_state.get_workspaces_in_os_window(os_wid_t)
        ws_snames_t = {m['session_name'] for m in in_win_t if m.get('session_name')}
        # Record outgoing session's active tab before switching
        cur_tab_t = getattr(tm_t, 'active_tab', None)
        if cur_tab_t is not None:
            cur_sn_t = shpool_state.tab_session_name(cur_tab_t)
            out_key = cur_sn_t if cur_sn_t in ws_snames_t else '__local__'
            if out_key != sname:
                shpool_state.record_session_active_tab(os_wid_t, out_key, getattr(cur_tab_t, 'id', None))

        tab_id_t = int(args[4]) if (len(args) > 4 and args[4].isdigit()) else None
        if sname == '__local__':
            local_tabs_t = [
                t for t in getattr(tm_t, 'tabs', ())
                if shpool_state.tab_session_name(t) not in ws_snames_t
            ]
            chosen_tab = None
            if tab_id_t is not None:
                chosen_tab = next((t for t in getattr(tm_t, 'tabs', ()) if t.id == tab_id_t), None)
            if chosen_tab is None and local_tabs_t:
                rem_tid = shpool_state.get_session_active_tab(os_wid_t, '__local__')
                if rem_tid is not None:
                    chosen_tab = next((t for t in local_tabs_t if t.id == rem_tid), None)
            if chosen_tab is None and local_tabs_t:
                hist = list(getattr(tm_t, 'active_tab_history', ()) or ())
                by_id = {t.id: t for t in local_tabs_t}
                for h_tid in reversed(hist):
                    if h_tid in by_id:
                        chosen_tab = by_id[h_tid]
                        break
            if chosen_tab is None and local_tabs_t:
                chosen_tab = local_tabs_t[0]
            if chosen_tab is not None:
                with suppress(Exception):
                    tm_t.set_active_tab(chosen_tab)
            with suppress(Exception):
                focus_os_window(os_wid_t)
            with suppress(Exception):
                shpool_state.sync_tab_bar_filter(boss)
            with suppress(Exception):
                tm_t.mark_tab_bar_dirty()
            return
        shpool_mux.switch_to_workspace_session(boss, os_wid_t, sname)
        if tab_id_t is not None:
            for t in getattr(tm_t, 'tabs', ()):
                if t.id == tab_id_t:
                    with suppress(Exception):
                        tm_t.set_active_tab(t)
                        tm_t.mark_tab_bar_dirty()
                    break
        with suppress(Exception):
            shpool_state.sync_tab_bar_filter(boss)
        with suppress(Exception):
            from kitty_mux import ctl_server
            ctl_server.sync_servers_for_boss(boss)
        return

    if action == 'move_tab_to_session':
        # Forms:
        #   move_tab_to_session next|prev
        #   move_tab_to_session <target_os_wid> <target_session_name> [tab_id]
        from kitty_mux import mainthread, registry
        if len(args) < 3:
            return
        arg2 = args[2].strip()

        def _os_win_ws_set(ow: int | None) -> set[str]:
            if ow is None:
                return set()
            return {m['session_name'] for m in shpool_state.get_workspaces_in_os_window(ow) if m.get('session_name')}

        def _adopt_local_session_name(tm_obj: Any, ws_set: set[str]) -> str:
            """Return the destination OS window's actual local session name (e.g. 'last' or '') so tabs stay grouped."""
            if tm_obj is None:
                return ''
            for cand_t in getattr(tm_obj, 'tabs', ()):
                t_sn = shpool_state.tab_session_name(cand_t)
                if registry.canonical_session_key(t_sn, ws_set) == registry.LOCAL_SESSION_KEY:
                    return t_sn
            return ''

        src_tm: Any = None
        src_tab: Any = None
        src_ow: int | None = None
        dst_ow: int | None = None
        dst_key: str = ''

        if arg2.lower() in ('next', 'prev', 'back', '-1', '+1'):
            if window is None:
                return
            src_tab = (window.tabref() if hasattr(window, 'tabref') else None) or tab
            if src_tab is None:
                return
            src_ow = shpool_state.os_window_id_for_window(window) or getattr(boss.active_tab_manager, 'os_window_id', None)
            src_tm = boss.os_window_map.get(src_ow) if src_ow is not None else None
            if src_tm is None or src_ow is None:
                return
            src_ws_set = _os_win_ws_set(src_ow)
            src_key = registry.canonical_session_key(shpool_state.tab_session_name(src_tab), src_ws_set)
            src_ws = shpool_state.get_os_window_workspace(src_ow, src_key) if src_key != registry.LOCAL_SESSION_KEY else None
            src_host = (src_ws.get('host') if src_ws else 'local') or 'local'

            ordered = shpool_state.get_ordered_sessions_in_os_window(boss, src_ow)
            same_host_sessions: list[str] = []
            for cand_sn in ordered:
                if cand_sn == registry.LOCAL_SESSION_KEY:
                    cand_host = 'local'
                else:
                    cand_ws = shpool_state.get_os_window_workspace(src_ow, cand_sn)
                    if not cand_ws or cand_ws.get('detached'):
                        continue
                    cand_host = (cand_ws.get('host') if cand_ws else '') or ''
                if cand_host == src_host:
                    same_host_sessions.append(cand_sn)

            if len(same_host_sessions) <= 1:
                _notify(boss, target_window_id, 'Move Tab', f'No other {src_host} session in this window')
                return
            delta = -1 if arg2.lower() in ('prev', 'back', '-1') else 1
            try:
                cur_idx = same_host_sessions.index(src_key)
                dst_key = same_host_sessions[(cur_idx + delta) % len(same_host_sessions)]
            except ValueError:
                dst_key = same_host_sessions[0]
            dst_ow = src_ow
        else:
            if len(args) < 4 or not arg2.isdigit():
                return
            dst_ow = int(arg2)
            raw_dst = args[3].strip()
            tab_id_arg = int(args[4]) if (len(args) > 4 and args[4].strip().isdigit()) else None
            if tab_id_arg is not None:
                for cand_tm in boss.all_tab_managers:
                    for cand_t in getattr(cand_tm, 'tabs', ()):
                        if cand_t.id == tab_id_arg:
                            src_tm = cand_tm
                            src_tab = cand_t
                            src_ow = getattr(cand_tm, 'os_window_id', None)
                            break
                    if src_tab is not None:
                        break
            elif tab is not None:
                src_tab = tab
                src_ow = shpool_state.os_window_id_for_window(window) or getattr(boss.active_tab_manager, 'os_window_id', None)
                src_tm = boss.os_window_map.get(src_ow) if src_ow is not None else None
            if src_tm is None or src_tab is None or src_ow is None or dst_ow not in boss.os_window_map:
                return
            src_ws_set = _os_win_ws_set(src_ow)
            dst_ws_set = _os_win_ws_set(dst_ow)
            src_key = registry.canonical_session_key(shpool_state.tab_session_name(src_tab), src_ws_set)
            # E-4a: Treat raw_dst as local ONLY for explicit local keys ('', '__local__', 'last');
            # refuse any other unregistered workspace name instead of silently turning it into local.
            if raw_dst in ('', registry.LOCAL_SESSION_KEY, 'last'):
                dst_key = registry.LOCAL_SESSION_KEY
            elif raw_dst in dst_ws_set:
                dst_key = raw_dst
            else:
                _notify(boss, target_window_id, 'Move Tab', f'Destination workspace {raw_dst} is not open')
                return
            src_ws = shpool_state.get_os_window_workspace(src_ow, src_key) if src_key != registry.LOCAL_SESSION_KEY else None
            src_host = (src_ws.get('host') if src_ws else 'local') or 'local'

        if dst_ow == src_ow and dst_key == src_key:
            return
        dst_ws = shpool_state.get_os_window_workspace(dst_ow, dst_key) if dst_key != registry.LOCAL_SESSION_KEY else None
        # D-5 / P0-5: Refuse placeholder or detached source/destination workspaces
        live_check = [w for w in getattr(src_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
        if not live_check:
            return
        if (src_ws is not None and src_ws.get('detached')) or any(registry.is_placeholder_window(w) for w in live_check):
            _notify(boss, target_window_id, 'Move Tab', 'Cannot move a taken-over/placeholder tab')
            return
        if dst_ws is not None and dst_ws.get('detached'):
            _notify(boss, target_window_id, 'Move Tab', 'Cannot move tab into a detached/taken-over workspace')
            return
        dst_host = (dst_ws.get('host') if dst_ws else 'local') or 'local'
        if dst_host != src_host:
            _notify(boss, target_window_id, 'Move Tab', f'Cannot move tab across hosts ({src_host} → {dst_host})')
            return
        # E-4c: Verify EVERY pane's resolved host matches dst_host (prevents moving a standalone
        # remote pane on devbox into a local workspace).
        pane_hosts = {
            ((registry.resolve_pane_identity(w) or {}).get('host') or 'local')
            for w in live_check
        }
        if any(ph != dst_host for ph in pane_hosts):
            _notify(
                boss,
                target_window_id,
                'Move Tab',
                f'Cannot move tab across hosts ({", ".join(sorted(pane_hosts))} → {dst_host})',
            )
            return
        # P0-5 #7.8: Refuse moving an unmanaged plain shell (no managed zmx PTY) into a workspace
        if dst_ws is not None:
            has_managed = any(
                bool((registry.resolve_pane_identity(w) or {}).get('session'))
                for w in live_check
            )
            if not has_managed:
                _notify(boss, target_window_id, 'Move Tab', 'Cannot move an unmanaged local tab into a workspace')
                return

        src_tab_id = getattr(src_tab, 'id', None)
        src_tabs = [
            t for t in getattr(src_tm, 'tabs', ())
            if registry.canonical_session_key(shpool_state.tab_session_name(t), _os_win_ws_set(src_ow)) == src_key
        ]
        is_final_tab_initial = (len(src_tabs) <= 1) and (src_ws is not None)

        def _execute_move() -> None:
            # P0-5 #7.9 / E-4b: Re-resolve and re-validate EVERYTHING inside _execute_move after confirm!
            cur_src_tm = boss.os_window_map.get(src_ow) if src_ow is not None else None
            cur_dst_tm = boss.os_window_map.get(dst_ow) if dst_ow is not None else None
            if cur_src_tm is None or cur_dst_tm is None:
                return
            cur_src_tab = next((t for t in getattr(cur_src_tm, 'tabs', ()) if getattr(t, 'id', None) == src_tab_id), None)
            if cur_src_tab is None:
                return
            live_wins = [w for w in getattr(cur_src_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
            if not live_wins or any(registry.is_placeholder_window(w) for w in live_wins):
                return

            cur_src_ws_set = _os_win_ws_set(src_ow)
            cur_dst_ws_set = _os_win_ws_set(dst_ow)
            cur_src_key = registry.canonical_session_key(shpool_state.tab_session_name(cur_src_tab), cur_src_ws_set)
            # E-4b: Stale confirm guard — if tab already moved into dst, abort instead of self-deleting!
            if dst_ow == src_ow and cur_src_key == dst_key:
                return
            cur_src_ws = shpool_state.get_os_window_workspace(src_ow, cur_src_key) if cur_src_key != registry.LOCAL_SESSION_KEY else None
            cur_dst_ws = shpool_state.get_os_window_workspace(dst_ow, dst_key) if dst_key != registry.LOCAL_SESSION_KEY else None
            if (cur_src_ws is not None and cur_src_ws.get('detached')) or (cur_dst_ws is not None and cur_dst_ws.get('detached')):
                _notify(boss, target_window_id, 'Move Tab', 'Workspace became detached; move cancelled')
                return
            if dst_key != registry.LOCAL_SESSION_KEY and cur_dst_ws is None:
                _notify(boss, target_window_id, 'Move Tab', 'Destination workspace is no longer open')
                return
            cur_src_host = (cur_src_ws.get('host') if cur_src_ws else 'local') or 'local'
            cur_dst_host = (cur_dst_ws.get('host') if cur_dst_ws else 'local') or 'local'
            if cur_src_host != cur_dst_host:
                _notify(boss, target_window_id, 'Move Tab', f'Cannot move tab across hosts ({cur_src_host} → {cur_dst_host})')
                return
            cur_pane_hosts = {
                ((registry.resolve_pane_identity(w) or {}).get('host') or 'local')
                for w in live_wins
            }
            if any(ph != cur_dst_host for ph in cur_pane_hosts):
                _notify(boss, target_window_id, 'Move Tab', f'Cannot move tab across hosts ({", ".join(sorted(cur_pane_hosts))} → {cur_dst_host})')
                return
            if cur_dst_ws is not None and cur_src_ws is not None and cur_dst_ws['ws_id'] == cur_src_ws['ws_id']:
                return

            cur_src_tabs = [
                t for t in getattr(cur_src_tm, 'tabs', ())
                if registry.canonical_session_key(shpool_state.tab_session_name(t), cur_src_ws_set) == cur_src_key
            ]
            is_final_tab = (len(cur_src_tabs) <= 1) and (cur_src_ws is not None)

            moved_sessions: list[str] = []
            for w in live_wins:
                ident = registry.resolve_pane_identity(w) or {}
                s = (ident.get('session') or '').strip()
                if s and s not in moved_sessions:
                    moved_sessions.append(s)

            active_w = getattr(cur_src_tab, 'active_window', None) or live_wins[0]
            eff_dst_sn = (
                cur_dst_ws['session_name']
                if cur_dst_ws is not None
                else _adopt_local_session_name(cur_dst_tm, cur_dst_ws_set)
            )

            if cur_src_ws is not None:
                shpool_state.set_os_window_detaching(src_ow, True, session_name=cur_src_key)
            if cur_dst_ws is not None:
                shpool_state.set_os_window_detaching(dst_ow, True, session_name=dst_key)

            keep_src_detaching_for_transfer = bool(is_final_tab and cur_src_ws is not None and moved_sessions)
            moved_tab = cur_src_tab
            moved_tm = cur_src_tm
            try:
                if dst_ow != src_ow:
                    # P0-5 #7.10: Use boss._move_tab_to to preserve split tree, layout, and scrollback!
                    new_t = boss._move_tab_to(cur_src_tab, dst_ow)
                    if new_t is None:
                        keep_src_detaching_for_transfer = False
                        return
                    moved_tab = new_t
                    moved_tm = boss.os_window_map.get(dst_ow) or cur_dst_tm
                    live_wins = [w for w in getattr(moved_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]

                registry.transfer_panes_workspace(
                    live_wins,
                    dst_host=(cur_dst_ws['host'] if cur_dst_ws is not None else ''),
                    dst_ws_id=(cur_dst_ws['ws_id'] if cur_dst_ws is not None else ''),
                    dst_ws_name=((cur_dst_ws.get('ws_name') or cur_dst_ws['ws_id']) if cur_dst_ws is not None else ''),
                    dst_session_name=eff_dst_sn,
                    tab=moved_tab,
                )
            except Exception:
                keep_src_detaching_for_transfer = False
                raise
            finally:
                # Always reset detaching flags (except final-tab src held until transfer_panes completes, E-4d)
                if cur_dst_ws is not None:
                    shpool_state.set_os_window_detaching(dst_ow, False, session_name=dst_key)
                if cur_src_ws is not None and not keep_src_detaching_for_transfer:
                    shpool_state.set_os_window_detaching(src_ow, False, session_name=cur_src_key)

            # P0-5 #7.1 / #9.11 / E-4d: Atomic remote transfer_panes under flock rewriting both manifests
            # (and deleting src manifest when its pane list becomes empty — never PTY-name prefix!)
            if cur_src_ws is not None and moved_sessions:
                t_host = cur_src_ws['host']
                t_src_id = cur_src_ws['ws_id']
                t_dst_id = cur_dst_ws['ws_id'] if cur_dst_ws is not None else ''
                t_cid = cur_src_ws['client_id']
                dst_payload = (
                    shpool_mux.serialize_tab_manager_to_workspace(moved_tm, cur_dst_ws, shpool_state)
                    if (cur_dst_ws is not None and moved_tm is not None)
                    else None
                )
                ws_sync.reset_saved_sig(t_host, t_src_id)
                if t_dst_id:
                    ws_sync.reset_saved_sig(t_host, t_dst_id)

                def _on_transfer_done(res: Any, exc: BaseException | None) -> None:
                    ok_tr = exc is None and isinstance(res, tuple) and bool(res[0])
                    if not ok_tr:
                        err_msg = str(exc) if exc is not None else (str(res[2]) if isinstance(res, tuple) and len(res) > 2 else 'transfer failed')
                        _notify(boss, target_window_id, f'Transfer failed ({t_host})', err_msg)
                        if is_final_tab:
                            shpool_state.set_os_window_detaching(src_ow, False, session_name=cur_src_key)
                            # Unregister only if remote confirmed gone/taken_over; never schedule dst save
                            # on taken_over/error so we don't split ownership across manifests (E-4d).
                            if err_msg in ('taken_over', 'not_found'):
                                ws_sync.clear_workspace(t_host, t_src_id)
                                shpool_state.unregister_os_window_workspace(src_ow, cur_src_key)
                                ws_sync.save_desired_open_workspaces()
                        elif err_msg != 'taken_over':
                            ws_sync.schedule_save(boss, src_ow, session_name=cur_src_key)
                        return

                    data = res[1] if isinstance(res[1], dict) else {}
                    if is_final_tab:
                        ws_sync.clear_workspace(t_host, t_src_id)
                        shpool_state.unregister_os_window_workspace(src_ow, cur_src_key)
                        ws_sync.save_desired_open_workspaces()
                    elif isinstance(data.get('src_rev'), int):
                        registry.update_workspace_rev(src_ow, data['src_rev'], session_name=cur_src_key)
                        ws_sync.schedule_save(boss, src_ow, session_name=cur_src_key)
                    else:
                        ws_sync.schedule_save(boss, src_ow, session_name=cur_src_key)
                    if isinstance(data.get('dst_rev'), int) and cur_dst_ws is not None:
                        registry.update_workspace_rev(dst_ow, data['dst_rev'], session_name=dst_key)

                mainthread.run_async(
                    lambda: shpool_mux.transfer_panes(
                        t_host, t_src_id, t_dst_id, moved_sessions, t_cid, dst_payload=dst_payload
                    ),
                    _on_transfer_done,
                    name=f'kitty-mux-transfer-{t_src_id}',
                )
            else:
                if is_final_tab and cur_src_ws is not None:
                    # E-4d: Empty final tab (no moved_sessions) still cleans up empty remote manifest if owner.
                    e_host = cur_src_ws['host']
                    e_src_id = cur_src_ws['ws_id']
                    e_cid = cur_src_ws['client_id']
                    ws_sync.clear_workspace(e_host, e_src_id)
                    shpool_state.unregister_os_window_workspace(src_ow, cur_src_key)
                    ws_sync.save_desired_open_workspaces()
                    mainthread.run_async(
                        lambda: shpool_mux.delete_workspace_if_owner(e_host, e_src_id, e_cid),
                        lambda _r, _e: None,
                        name=f'kitty-mux-del-empty-{e_src_id}',
                    )
                if cur_dst_ws is not None:
                    ws_sync.schedule_save(boss, dst_ow, session_name=dst_key)

            # Follow the moved tab into the destination session
            if moved_tm is not None and moved_tab is not None:
                with suppress(Exception):
                    moved_tm.set_active_tab(moved_tab)
                if active_w is not None and not getattr(active_w, 'destroyed', False):
                    with suppress(Exception):
                        boss.set_active_window(active_w)
            if eff_dst_sn and dst_key != registry.LOCAL_SESSION_KEY:
                with suppress(Exception):
                    from kitty.session import append_to_session_history
                    append_to_session_history(eff_dst_sn)
            with suppress(Exception):
                focus_os_window(dst_ow)
            with suppress(Exception):
                shpool_state.sync_tab_bar_filter(boss)
            with suppress(Exception):
                cur_src_tm.mark_tab_bar_dirty()
            if moved_tm is not None and moved_tm is not cur_src_tm:
                with suppress(Exception):
                    moved_tm.mark_tab_bar_dirty()

        if is_final_tab_initial and src_ws is not None:
            ws_label = src_ws.get('ws_name') or src_ws['ws_id']
            dst_label = (dst_ws.get('ws_name') or dst_ws['ws_id']) if dst_ws else 'local'
            confirm_win = getattr(src_tab, 'active_window', None) or window

            def _on_confirm_final_move(confirmed: bool) -> None:
                if confirmed:
                    _execute_move()

            boss.confirm(
                f"Move final tab to '{dst_label}' and DELETE empty workspace '{ws_label}' on {src_host}?",
                _on_confirm_final_move,
                window=confirm_win,
                title='Move Final Tab',
            )
            return

        _execute_move()
        return

    if action == 'move_workspace_os_window':
        # P0-5 #8.2 / E-1: Move live tabs of an open workspace to another OS window (or 'new') without claiming/rebuilding
        # Form: move_workspace_os_window <src_os_wid> <session_name> <dst_os_wid|new> [focus_tab_idx]
        if len(args) < 5:
            return
        raw_src, sname, raw_dst = args[2].strip(), args[3].strip(), args[4].strip()
        if not raw_src.isdigit() or not sname:
            return
        dst_wid_arg: int | None = int(raw_dst) if raw_dst.isdigit() else None
        focus_idx_mv: int | None = int(args[5].strip()) if (len(args) > 5 and args[5].strip().isdigit()) else None
        res_ow = shpool_mux.move_workspace_to_os_window(
            boss, int(raw_src), dst_wid_arg, sname, shpool_state, focus_tab_idx=focus_idx_mv
        )
        if res_ow is None:
            _notify(boss, target_window_id, 'Move Workspace', f'Could not move workspace {sname}')
        return

    if action == 'reorder_session':
        if len(args) < 5:
            return
        raw_wid, sname, raw_dir = args[2], args[3], args[4].strip().lower()
        if not raw_wid.isdigit():
            return
        os_wid_r = int(raw_wid)
        delta = -1 if raw_dir in ('up', 'prev', '-1') else 1
        shpool_state.reorder_session_in_os_window(boss, os_wid_r, sname, delta)
        tm_r = boss.os_window_map.get(os_wid_r)
        if tm_r is not None:
            with suppress(Exception):
                tm_r.mark_tab_bar_dirty()
        return

    if action == 'detach_session':
        if len(args) < 4:
            return
        raw_wid, sname = args[2], args[3]
        if not raw_wid.isdigit():
            return
        shpool_mux.detach_workspace_session(boss, int(raw_wid), sname, shpool_state)
        return

    if action in ('copy_mode', 'copy_mode_search'):
        if window is None:
            return
        # Check if active window is already the copy_mode overlay (toggle / search)
        cur_cmd = list(getattr(getattr(window, 'child', None), 'cmdline', ()) or ())
        if any(os.path.basename(tok) == 'copy_mode.py' for tok in cur_cmd):
            if action == 'copy_mode':
                with suppress(Exception):
                    boss.close_window_no_confirm(window)
            else:
                with suppress(Exception):
                    window.write_to_child('/')
            return
        try:
            raw_text = window.as_text(as_ansi=True, add_history=True)
        except Exception as err:
            log_error(f'kitty_mux copy_mode capture failed: {err}')
            return
        state_d = paths.ensure_state_dir()
        import tempfile
        fd, tmp_path = tempfile.mkstemp(prefix='.copy-mode-', suffix='.ansi', dir=state_d)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(raw_text)
        except Exception as err:
            with suppress(OSError):
                os.unlink(tmp_path)
            log_error(f'kitty_mux copy_mode write failed: {err}')
            return
        launch_args = ['--type=overlay', '--title=Copy Mode', PYTHON_BIN, COPY_MODE_SCRIPT]
        if action == 'copy_mode_search':
            launch_args.append('--search')
        launch_args.append(tmp_path)
        boss.launch(*launch_args)
        return

    if action in ('join_pane', 'break_pane', 'move_pane_edge'):
        if window is None or tab is None:
            return
        os_wid_cur = shpool_state.os_window_id_for_window(window) or getattr(boss.active_tab_manager, 'os_window_id', None)
        tm_cur = boss.os_window_map.get(os_wid_cur) if os_wid_cur is not None else None
        if tm_cur is None:
            return
        sname = shpool_state.window_session_name(window)
        ws_meta = shpool_state.get_workspace_for_window(window)

        def _schedule_ws_save() -> None:
            if not ws_meta or os_wid_cur is None:
                return
            ws_sync.schedule_save(boss, os_wid_cur, session_name=sname or None)

        if action == 'move_pane_edge':
            live_wins = [w for w in getattr(tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
            if len(live_wins) <= 1:
                _notify(boss, target_window_id, 'Move Pane', 'Only 1 pane in current tab')
                return
            raw_dir = (args[2] if len(args) > 2 else '').strip().lower()
            edge_map = {'left': 'left', 'right': 'right', 'up': 'top', 'top': 'top', 'down': 'bottom', 'bottom': 'bottom'}
            edge = edge_map.get(raw_dir)
            if not edge:
                return
            with suppress(Exception):
                tab.goto_layout('splits')
                tab.layout_action('move_to_screen_edge', (edge,))
            _schedule_ws_save()
            return

        if action == 'break_pane':
            live_wins = [w for w in getattr(tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
            if len(live_wins) <= 1:
                _notify(boss, target_window_id, 'Break Pane', 'Pane is already alone in its tab')
                return
            if ws_meta and os_wid_cur is not None:
                shpool_state.set_os_window_detaching(os_wid_cur, True, session_name=sname or None)
            try:
                boss._move_window_to(
                    window=window,
                    target_tab_id='new',
                    target_os_window_id=os_wid_cur,
                    new_tab_location='neighbor',
                )
                if sname:
                    new_t_bp = window.tabref() if hasattr(window, 'tabref') else None
                    shpool_state.set_tab_session_name(new_t_bp, sname)
                    if (getattr(window, 'created_in_session_name', None) or '') != sname:
                        with suppress(Exception):
                            window.created_in_session_name = sname
            finally:
                if ws_meta and os_wid_cur is not None:
                    shpool_state.set_os_window_detaching(os_wid_cur, False, session_name=sname or None)
            with suppress(Exception):
                tm_cur.mark_tab_bar_dirty()
            _schedule_ws_save()
            return

        # join_pane <prev|next> — D-8: restrict candidates strictly to tabs in the SAME session!
        from kitty_mux import registry
        direction = (args[2] if len(args) > 2 else 'prev').strip().lower()
        delta = 1 if direction in ('next', 'right', '+1', '>') else -1
        ws_set_j = {
            m['session_name']
            for m in (shpool_state.get_workspaces_in_os_window(os_wid_cur) if os_wid_cur is not None else ())
            if m.get('session_name')
        }
        cur_tab_key = registry.canonical_session_key(shpool_state.tab_session_name(tab), ws_set_j)
        all_vis = list(getattr(tm_cur, 'tabs_to_be_shown_in_tab_bar', ()) or getattr(tm_cur, 'tabs', ()))
        visible_tabs = [
            t for t in all_vis
            if registry.canonical_session_key(shpool_state.tab_session_name(t), ws_set_j) == cur_tab_key
        ]
        if len(visible_tabs) <= 1:
            _notify(boss, target_window_id, 'Join Pane', 'Only 1 tab in current session')
            return
        try:
            cur_idx = visible_tabs.index(tab)
        except ValueError:
            return
        target_tab = visible_tabs[(cur_idx + delta) % len(visible_tabs)]
        if target_tab is tab:
            return
        if ws_meta and os_wid_cur is not None:
            shpool_state.set_os_window_detaching(os_wid_cur, True, session_name=sname or None)
        try:
            with suppress(Exception):
                target_tab.goto_layout('splits')
            boss._move_window_to(window=window, target_tab_id=target_tab.id)
            if sname and (getattr(window, 'created_in_session_name', None) or '') != sname:
                with suppress(Exception):
                    window.created_in_session_name = sname
            with suppress(Exception):
                tm_cur.set_active_tab(target_tab)
                boss.set_active_window(window)
        finally:
            if ws_meta and os_wid_cur is not None:
                shpool_state.set_os_window_detaching(os_wid_cur, False, session_name=sname or None)
        with suppress(Exception):
            tm_cur.mark_tab_bar_dirty()
        _schedule_ws_save()
        return

    if action == 'set_session_color':
        if len(args) < 4:
            return
        sname, color = args[2].strip(), args[3].strip().lower()
        if sname and color:
            shpool_state.set_session_color(sname, color)
            for tm_c in boss.all_tab_managers:
                with suppress(Exception):
                    tm_c.mark_tab_bar_dirty()
        return

    if action in ('cycle_workspace', 'prev_workspace'):
        os_wid_cur = shpool_state.os_window_id_for_window(window) or getattr(boss.active_tab_manager, 'os_window_id', None)
        if action == 'prev_workspace':
            from kitty.session import goto_previous_session
            with suppress(Exception):
                goto_previous_session(boss, -1)
            tm_cur = boss.os_window_map.get(os_wid_cur) if os_wid_cur is not None else None
            if tm_cur is not None:
                with suppress(Exception):
                    tm_cur.mark_tab_bar_dirty()
            return

        direction = -1 if (len(args) > 2 and args[2].strip().lower() in ('prev', 'back', '-1')) else 1
        in_win = shpool_state.get_workspaces_in_os_window(os_wid_cur)
        tm_cur = boss.os_window_map.get(os_wid_cur) if os_wid_cur is not None else None
        ws_snames = {m['session_name'] for m in in_win if m.get('session_name')}
        local_tabs: list[Any] = []
        if tm_cur is not None:
            for t in getattr(tm_cur, 'tabs', ()):
                t_sn = shpool_state.tab_session_name(t)
                if t_sn not in ws_snames:
                    local_tabs.append(t)
        ordered_names = shpool_state.get_ordered_sessions_in_os_window(boss, os_wid_cur)
        candidates: list[tuple[int, str]] = [
            (os_wid_cur, sn) for sn in ordered_names if os_wid_cur is not None
        ]
        if len(candidates) <= 1:
            return
        cur_tab = getattr(tm_cur, 'active_tab', None) if tm_cur is not None else None
        cur_t_sname = shpool_state.tab_session_name(cur_tab) if cur_tab is not None else ''
        if cur_t_sname in ws_snames and os_wid_cur is not None:
            cur_pair: tuple[int, str] | None = (os_wid_cur, cur_t_sname)
            if cur_tab is not None:
                shpool_state.record_session_active_tab(os_wid_cur, cur_t_sname, getattr(cur_tab, 'id', None))
        elif local_tabs and os_wid_cur is not None:
            cur_pair = (os_wid_cur, '__local__')
            if cur_tab is not None:
                shpool_state.record_session_active_tab(os_wid_cur, '__local__', getattr(cur_tab, 'id', None))
        else:
            cur_pair = None
        try:
            idx = candidates.index(cur_pair) if cur_pair is not None else 0
            nxt_ow, nxt_sname = candidates[(idx + direction) % len(candidates)]
        except ValueError:
            nxt_ow, nxt_sname = candidates[0]
        if nxt_ow is not None:
            if nxt_sname == '__local__' and local_tabs and tm_cur is not None:
                target_local = None
                rem_tid = shpool_state.get_session_active_tab(nxt_ow, '__local__')
                if rem_tid is not None:
                    target_local = next((t for t in local_tabs if getattr(t, 'id', None) == rem_tid), None)
                if target_local is None:
                    hist = list(getattr(tm_cur, 'active_tab_history', ()) or ())
                    local_by_id = {getattr(t, 'id', None): t for t in local_tabs}
                    for h_tid in reversed(hist):
                        if h_tid in local_by_id:
                            target_local = local_by_id[h_tid]
                            break
                if target_local is None:
                    target_local = local_tabs[0]
                with suppress(Exception):
                    tm_cur.set_active_tab(target_local)
                with suppress(Exception):
                    focus_os_window(nxt_ow)
                with suppress(Exception):
                    shpool_state.sync_tab_bar_filter(boss)
                with suppress(Exception):
                    tm_cur.mark_tab_bar_dirty()
            else:
                shpool_mux.switch_to_workspace_session(boss, nxt_ow, nxt_sname)
                with suppress(Exception):
                    shpool_state.sync_tab_bar_filter(boss)
        return

    if action == 'attach_workspace':
        from kitty_mux import mainthread, registry
        if len(args) < 4:
            return
        ws_host, ws_id = args[2], args[3]
        target_wid = _resolve_target_os_wid(args[4] if len(args) > 4 else 'current')
        focus_idx_at: int | None = int(args[5].strip()) if (len(args) > 5 and args[5].strip().isdigit()) else None
        found = shpool_state.find_workspace(ws_host, ws_id)
        if found is not None and found[0] in boss.os_window_map:
            existing_wid, existing_sname = found
            existing_meta = shpool_state.get_os_window_workspace(existing_wid, existing_sname)
            if existing_meta and existing_meta.get('detached'):
                if not registry.mark_attaching(ws_host, ws_id):
                    return
                cid, ohost = shpool_mux.get_client_identity()

                def _on_reattach(res: Any, err: BaseException | None) -> None:
                    registry.clear_attaching(ws_host, ws_id)
                    # E-4f: Re-check that the detached placeholder workspace wasn't dismissed while claim was in flight.
                    cur_meta = shpool_state.get_os_window_workspace(existing_wid, existing_sname)
                    if not cur_meta or not cur_meta.get('detached') or existing_wid not in boss.os_window_map:
                        return
                    ws_d, claim_err = (res if (err is None and isinstance(res, tuple)) else (None, str(err)))
                    if ws_d is not None:
                        ok = shpool_mux.rebuild_workspace_in_os_window(
                            boss,
                            existing_wid,
                            ws_host,
                            ws_d,
                            shpool_state,
                            client_id=cid,
                            owner_host=ohost,
                            focus_tab_idx=focus_idx_at,
                        )
                        if not ok:
                            _notify(boss, target_window_id, f'Attach failed ({ws_host})', 'Invalid workspace manifest or session build failed')
                    elif claim_err:
                        _notify(boss, target_window_id, f'Attach failed ({ws_host})', str(claim_err))

                mainthread.run_async(
                    lambda: shpool_mux.claim_workspace(ws_host, ws_id, client_id=cid, owner_host=ohost),
                    _on_reattach,
                    name=f'kitty-mux-attach-{ws_id}',
                )
            else:
                shpool_mux.switch_to_workspace_session(
                    boss, existing_wid, existing_sname, focus_tab_idx=focus_idx_at
                )
            return

        if not registry.mark_attaching(ws_host, ws_id):
            return
        cid, ohost = shpool_mux.get_client_identity()

        def _on_attach(res: Any, err: BaseException | None) -> None:
            registry.clear_attaching(ws_host, ws_id)
            ws_d, claim_err = (res if (err is None and isinstance(res, tuple)) else (None, str(err)))
            if ws_d is not None:
                # Re-check in case another attach completed first
                already = shpool_state.find_workspace(ws_host, ws_id)
                if already is not None and already[0] in boss.os_window_map:
                    shpool_mux.switch_to_workspace_session(
                        boss, already[0], already[1], focus_tab_idx=focus_idx_at
                    )
                    return
                if target_wid is not None and target_wid in boss.os_window_map:
                    ok = shpool_mux.open_workspace_in_os_window(
                        boss,
                        target_wid,
                        ws_host,
                        ws_d,
                        shpool_state,
                        client_id=cid,
                        owner_host=ohost,
                        focus_tab_idx=focus_idx_at,
                    )
                else:
                    ok = shpool_mux.open_workspace_in_new_os_window(
                        boss,
                        ws_host,
                        ws_d,
                        shpool_state,
                        client_id=cid,
                        owner_host=ohost,
                        focus_tab_idx=focus_idx_at,
                    ) is not None
                if not ok:
                    reason = (
                        'Workspace is already open in another window'
                        if shpool_state.find_workspace(ws_host, ws_id) is not None
                        else 'Failed to open workspace session'
                    )
                    _notify(boss, target_window_id, f'Attach failed ({ws_host})', reason)
            elif claim_err:
                _notify(boss, target_window_id, f'Attach failed ({ws_host})', str(claim_err))

        mainthread.run_async(
            lambda: shpool_mux.claim_workspace(ws_host, ws_id, client_id=cid, owner_host=ohost),
            _on_attach,
            name=f'kitty-mux-attach-{ws_id}',
        )
        return

    if action == 'new_workspace':
        from kitty_mux import mainthread
        if len(args) < 3:
            return
        ws_host = args[2]
        ws_name = args[3] if len(args) > 3 and args[3].strip() else 'main'
        init_cwd = args[4] if len(args) > 4 else ''
        target_wid = _resolve_target_os_wid(args[5] if len(args) > 5 else 'current')
        cid, ohost = shpool_mux.get_client_identity()

        def _on_new(res: Any, err: BaseException | None) -> None:
            ws_d, create_err = (res if (err is None and isinstance(res, tuple)) else (None, str(err)))
            if ws_d is not None:
                if target_wid is not None and target_wid in boss.os_window_map:
                    ok = shpool_mux.open_workspace_in_os_window(
                        boss, target_wid, ws_host, ws_d, shpool_state, client_id=cid, owner_host=ohost
                    )
                else:
                    ok = shpool_mux.open_workspace_in_new_os_window(
                        boss, ws_host, ws_d, shpool_state, client_id=cid, owner_host=ohost
                    ) is not None
                if not ok:
                    _notify(boss, target_window_id, f'Create workspace failed ({ws_host})', 'Failed to open workspace session')
            elif create_err:
                _notify(boss, target_window_id, f'Create workspace failed ({ws_host})', str(create_err))

        mainthread.run_async(
            lambda: shpool_mux.create_workspace(
                ws_host, ws_name, client_id=cid, owner_host=ohost, initial_cwd=init_cwd
            ),
            _on_new,
            name=f'kitty-mux-new-{ws_host}',
        )
        return

    if action == 'new_local_tab':
        ctx = shpool_state.detect_remote_context(window)
        if ctx['host']:
            boss.launch('--type=tab', '--cwd', os.path.expanduser('~'))
        else:
            boss.launch('--type=tab', '--cwd=current')
        return

    if action == 'detach_workspace':
        os_wid_cur = shpool_state.os_window_id_for_window(window) or getattr(boss.active_tab_manager, 'os_window_id', None)
        ws_meta = (
            shpool_state.get_workspace_for_window(window)
            or shpool_state.get_active_workspace_for_os_window(boss, os_wid_cur)
        )
        if ws_meta and os_wid_cur is not None:
            sname = ws_meta.get('session_name') or shpool_state.make_kitty_session_name(ws_meta['host'], ws_meta['ws_id'])
            host_disp = mux_config.display_host_alias(ws_meta['host'])
            ws_label = ws_meta.get('ws_name') or ws_meta.get('ws_id') or sname

            def _on_confirm_detach(confirmed: bool) -> None:
                if confirmed:
                    shpool_mux.detach_workspace_session(boss, os_wid_cur, sname, shpool_state)

            boss.confirm(
                f"Detach workspace '{host_disp}:{ws_label}'? (Remote shells keep running)",
                _on_confirm_detach,
                window=window,
                title='Detach Workspace',
            )
        else:
            _notify(boss, target_window_id, 'Detach Workspace', 'Active tab is not a workspace')
        return

    if action == 'find_tab':
        cur_ow = shpool_state.os_window_id_for_window(window) or getattr(boss.active_tab_manager, 'os_window_id', None)

        def _jump_query(raw_q: str | None) -> None:
            q = (raw_q or '').strip()
            if not q:
                return
            ql = q.lower()
            tbmod = sys.modules.get('kitty_mux.tab_bar')

            best_rank: tuple[int, int, int] | None = None
            best_target: tuple[Any, Any] | None = None
            seq = 0

            for cand_tm in boss.all_tab_managers:
                ow_id = getattr(cand_tm, 'os_window_id', None)
                ow_pen = 0 if (cur_ow is not None and ow_id == cur_ow) else 1
                for cand_tab in getattr(cand_tm, 'tabs', ()):
                    seq += 1
                    live_ws = [w for w in getattr(cand_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
                    primary_names: list[str] = []
                    secondary_names: list[str] = []

                    t_name = (getattr(cand_tab, 'name', '') or '').strip()
                    t_title = (getattr(cand_tab, 'title', '') or '').strip()
                    if t_name:
                        primary_names.append(t_name)
                    if t_title:
                        primary_names.append(t_title)

                    for w in live_ws:
                        uv = getattr(w, 'user_vars', None) or {}
                        tn = (uv.get('tab_name') or '').strip()
                        if tn:
                            primary_names.append(tn)
                        wt = (getattr(w, 'title', '') or '').strip()
                        if wt:
                            primary_names.append(wt)
                        w_ctx = shpool_state.detect_remote_context(w)
                        host = (w_ctx.get('host') or '').strip()
                        sess = (w_ctx.get('session') or '').strip()
                        cwd = ''
                        if host and sess and tbmod is not None and hasattr(tbmod, 'get_cached_session_cwds'):
                            cwd = (tbmod.get_cached_session_cwds(host).get(sess) or '').strip()
                        if not cwd and host and sess:
                            tmet = telemetry.get_host_telemetry(host)
                            if isinstance(tmet, dict) and isinstance(tmet.get('session_cwds'), dict):
                                cwd = (tmet['session_cwds'].get(sess) or '').strip()
                        if not cwd:
                            cwd = (w_ctx.get('cwd') or '').strip()
                        if not cwd and not host:
                            with suppress(Exception):
                                cwd = (getattr(w, 'cwd_of_child', '') or '').strip()
                        if cwd:
                            if tbmod is not None and hasattr(tbmod, '_workspace_or_dir'):
                                ws_dir = (tbmod._workspace_or_dir(cwd) or '').strip()
                                if ws_dir:
                                    primary_names.append(ws_dir)
                            primary_names.append(os.path.basename(cwd.rstrip('/')) or cwd)
                        ws_nm = (uv.get('shpool_ws_name') or '').strip()
                        if ws_nm:
                            secondary_names.append(ws_nm)

                    match_tier: int | None = None
                    for nm in primary_names:
                        nml = nm.lower()
                        if nml == ql:
                            match_tier = 0
                            break
                        if nml.startswith(ql):
                            match_tier = min(match_tier, 1) if match_tier is not None else 1
                        elif ql in nml:
                            match_tier = min(match_tier, 2) if match_tier is not None else 2
                    if match_tier is None:
                        for nm in secondary_names:
                            if ql in nm.lower():
                                match_tier = 3
                                break

                    if match_tier is not None:
                        rank = (match_tier, ow_pen, seq)
                        if best_rank is None or rank < best_rank:
                            best_rank = rank
                            best_target = (cand_tm, cand_tab)

            if best_target is None:
                _notify(boss, target_window_id, 'Goto Tab', f'No tab matching: {q}')
                return

            matched_tm, matched_tab = best_target
            target_ow = getattr(matched_tm, 'os_window_id', None)
            cur_tab_on_tm = getattr(matched_tm, 'active_tab', None)
            target_sn = shpool_state.tab_session_name(matched_tab)
            if cur_tab_on_tm is not None and cur_tab_on_tm is not matched_tab and target_ow is not None:
                cur_sn = shpool_state.tab_session_name(cur_tab_on_tm)
                if cur_sn != target_sn:
                    shpool_state.record_session_active_tab(
                        target_ow, cur_sn or '__local__', getattr(cur_tab_on_tm, 'id', None)
                    )
            with suppress(Exception):
                matched_tm.set_active_tab(matched_tab)
            if target_sn:
                with suppress(Exception):
                    from kitty.session import append_to_session_history
                    append_to_session_history(target_sn)
            if target_ow is not None:
                with suppress(Exception):
                    focus_os_window(target_ow)
            with suppress(Exception):
                shpool_state.sync_tab_bar_filter(boss)
            with suppress(Exception):
                matched_tm.mark_tab_bar_dirty()

        if len(args) > 2 and args[2].strip():
            _jump_query(' '.join(args[2:]))
            return

        # Build live tab snapshot JSON for the shared kmux floating panel (tabs mode)
        tbmod = sys.modules.get('kitty_mux.tab_bar')
        tabs_snapshot: list[dict[str, Any]] = []
        seq = 0
        for win_num, cand_tm in enumerate(boss.all_tab_managers, start=1):
            ow_id = getattr(cand_tm, 'os_window_id', None)
            if ow_id is None:
                continue
            in_cur = (cur_ow is not None and ow_id == cur_ow)
            active_t = getattr(cand_tm, 'active_tab', None)
            in_win_ws = shpool_state.get_workspaces_in_os_window(ow_id)
            ws_snames_ow = {m['session_name'] for m in in_win_ws if m.get('session_name')}
            for cand_tab in getattr(cand_tm, 'tabs', ()):
                live_ws = [w for w in getattr(cand_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
                if not live_ws:
                    continue
                seq += 1
                aw = getattr(cand_tab, 'active_window', None) or live_ws[0]
                uv_aw = getattr(aw, 'user_vars', None) or {}
                if uv_aw.get('kmux_aux_pane') == '1' or not uv_aw.get('shpool_session'):
                    for cand_w in live_ws:
                        uv_c = getattr(cand_w, 'user_vars', None) or {}
                        if uv_c.get('kmux_aux_pane') == '1':
                            continue
                        if uv_c.get('shpool_session'):
                            aw = cand_w
                            break
                uv = getattr(aw, 'user_vars', None) or {}
                w_ctx = shpool_state.detect_remote_context(aw)
                ws_meta_t = shpool_state.get_workspace_for_window(aw)
                host = (ws_meta_t.get('host') if ws_meta_t else None) or (w_ctx.get('host') or 'local')
                host_disp = mux_config.display_host_alias(host) if host != 'local' else 'local'
                sess = (w_ctx.get('session') or '').strip()
                raw_sn = shpool_state.tab_session_name(cand_tab) or '__local__'
                t_sn = raw_sn if raw_sn in ws_snames_ow else '__local__'
                ws_name = (
                    (ws_meta_t.get('ws_name') or ws_meta_t.get('ws_id'))
                    if ws_meta_t
                    else ('local' if (host == 'local' or t_sn == '__local__') else t_sn)
                )
                color = (
                    shpool_state.get_or_assign_session_color(t_sn)
                    if t_sn != '__local__'
                    else 'teal'
                )
                pin_icon = ''
                pin_badge = ''
                for w in live_ws:
                    uvw = getattr(w, 'user_vars', None) or {}
                    if not pin_icon:
                        pin_icon = (uvw.get('pin_icon') or '').strip()
                    if not pin_badge:
                        pin_badge = (uvw.get('pin_badge') or '').strip()

                t_name = (getattr(cand_tab, 'name', '') or '').strip()
                t_title = (getattr(aw, 'title', '') or getattr(cand_tab, 'title', '') or '').strip()
                if t_title in ('python3', 'python', 'ssh'):
                    t_title = ''

                cwd = ''
                if host != 'local' and sess:
                    if tbmod is not None and hasattr(tbmod, 'get_cached_session_cwds'):
                        cwd = (tbmod.get_cached_session_cwds(host).get(sess) or '').strip()
                    if not cwd:
                        tmet = telemetry.get_host_telemetry(host)
                        if isinstance(tmet, dict) and isinstance(tmet.get('session_cwds'), dict):
                            cwd = (tmet['session_cwds'].get(sess) or '').strip()
                if not cwd:
                    cwd = (w_ctx.get('cwd') or '').strip()
                if not cwd and host == 'local':
                    with suppress(Exception):
                        cwd = (getattr(aw, 'cwd_of_child', '') or '').strip()
                ws_dir = ''
                if cwd:
                    if tbmod is not None and hasattr(tbmod, '_workspace_or_dir'):
                        ws_dir = (tbmod._workspace_or_dir(cwd) or '').strip()
                    else:
                        ws_dir = os.path.basename(cwd.rstrip('/')) or cwd

                script_name = (uv.get('tab_name') or '').strip()
                if pin_icon and t_title:
                    label = t_title
                elif t_name:
                    label = t_name
                elif script_name:
                    label = script_name
                elif not sess and t_title and (tbmod is None or tbmod._is_meaningful_app_title(t_title, cwd)):
                    label = t_title
                elif ws_dir:
                    label = ws_dir
                elif t_title:
                    label = t_title
                else:
                    label = f'tab {seq}'

                tabs_snapshot.append({
                    'seq': seq,
                    'os_wid': ow_id,
                    'win_num': win_num,
                    'in_current_win': in_cur,
                    'tab_id': cand_tab.id,
                    'session_name': t_sn,
                    'host': host,
                    'host_disp': host_disp,
                    'ws_name': ws_name,
                    'color': color,
                    'pin_icon': pin_icon,
                    'pin_badge': pin_badge,
                    'label': label,
                    'title': t_title,
                    'is_active': (cand_tab is active_t),
                })

        _open_sp_panel(boss, window, panel_mode='tabs', tabs_snapshot=tabs_snapshot)
        return

    if action == 'goto_tab':
        if len(args) < 3:
            return
        icon = args[2].strip()
        title_re_raw = args[3].strip() if len(args) > 3 else ''
        label = (args[4].strip() if len(args) > 4 else '') or icon
        title_pat = None
        if title_re_raw:
            with suppress(re.error):
                title_pat = re.compile(title_re_raw, re.IGNORECASE)

        matched_tm: Any = None
        matched_tab: Any = None
        fallback_tm: Any = None
        fallback_tab: Any = None

        for cand_tm in boss.all_tab_managers:
            for cand_tab in getattr(cand_tm, 'tabs', ()):
                live_ws = [w for w in getattr(cand_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
                if icon and any(
                    ((getattr(w, 'user_vars', None) or {}).get('pin_icon') or '').strip() == icon
                    for w in live_ws
                ):
                    matched_tm = cand_tm
                    matched_tab = cand_tab
                    break
                if fallback_tab is None and title_pat is not None:
                    t_names = [
                        (getattr(cand_tab, 'name', '') or '').strip(),
                        (getattr(cand_tab, 'title', '') or '').strip(),
                    ]
                    t_names.extend((getattr(w, 'title', '') or '').strip() for w in live_ws)
                    if any(nm and title_pat.search(nm) for nm in t_names):
                        fallback_tm = cand_tm
                        fallback_tab = cand_tab
            if matched_tab is not None:
                break

        if matched_tab is None:
            matched_tm, matched_tab = fallback_tm, fallback_tab

        if matched_tab is None or matched_tm is None:
            _notify(boss, target_window_id, 'Goto', f'{label} tab not found')
            return

        target_ow = getattr(matched_tm, 'os_window_id', None)
        cur_tab_on_tm = getattr(matched_tm, 'active_tab', None)
        target_sn = shpool_state.tab_session_name(matched_tab)
        if cur_tab_on_tm is not None and cur_tab_on_tm is not matched_tab and target_ow is not None:
            cur_sn = shpool_state.tab_session_name(cur_tab_on_tm)
            if cur_sn != target_sn:
                shpool_state.record_session_active_tab(
                    target_ow, cur_sn or '__local__', getattr(cur_tab_on_tm, 'id', None)
                )
        with suppress(Exception):
            matched_tm.set_active_tab(matched_tab)
        if target_sn:
            with suppress(Exception):
                from kitty.session import append_to_session_history
                append_to_session_history(target_sn)
        if target_ow is not None:
            with suppress(Exception):
                focus_os_window(target_ow)
        with suppress(Exception):
            shpool_state.sync_tab_bar_filter(boss)
        with suppress(Exception):
            matched_tm.mark_tab_bar_dirty()
        return

    if action == 'pin_tab':
        if window is None:
            return
        icon = args[2].strip() if len(args) > 2 else ''
        os_wid_cur = shpool_state.os_window_id_for_window(window) or getattr(boss.active_tab_manager, 'os_window_id', None)
        if icon:
            window.user_vars['pin_icon'] = icon
        else:
            targets = list(getattr(tab, 'windows', ())) if tab is not None else [window]
            for w in targets:
                if getattr(w, 'destroyed', False):
                    continue
                uv_w = getattr(w, 'user_vars', None)
                if isinstance(uv_w, dict):
                    uv_w.pop('pin_icon', None)
        tm_cur = boss.os_window_map.get(os_wid_cur) if os_wid_cur is not None else None
        if tm_cur is not None:
            with suppress(Exception):
                tm_cur.mark_tab_bar_dirty()
        ws_meta = shpool_state.get_workspace_for_window(window)
        if ws_meta and os_wid_cur is not None:
            sname = shpool_state.window_session_name(window)
            ws_sync.schedule_save(boss, os_wid_cur, session_name=sname or None)
        return

    if action == 'goto_last_tab':
        tm = boss.active_tab_manager
        if tm is None:
            return
        cur_tab = getattr(tm, 'active_tab', None)
        ow_id = getattr(tm, 'os_window_id', None)
        all_tabs = [t for t in getattr(tm, 'tabs', ()) if any(not getattr(w, 'destroyed', False) for w in getattr(t, 'windows', ()))]
        if not all_tabs:
            return
        ws_snames = {
            m['session_name']
            for m in (shpool_state.get_workspaces_in_os_window(ow_id) if ow_id is not None else ())
            if m.get('session_name')
        }
        cur_sn = shpool_state.tab_session_name(cur_tab) if cur_tab is not None else ''
        if cur_sn and cur_sn in ws_snames:
            vis_tabs = [t for t in all_tabs if shpool_state.tab_session_name(t) == cur_sn]
        else:
            vis_tabs = [t for t in all_tabs if shpool_state.tab_session_name(t) not in ws_snames]
        target = (vis_tabs or all_tabs)[-1]
        if target is not cur_tab:
            with suppress(Exception):
                tm.set_active_tab(target)
            with suppress(Exception):
                tm.mark_tab_bar_dirty()
        return

    if action == 'close_tab':
        cur_tab = (window.tabref() if (window is not None and hasattr(window, 'tabref')) else None) or tab
        if cur_tab is None:
            return
        live_ws = [w for w in getattr(cur_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
        if not live_ws:
            return
        from kitty_mux import mainthread, registry
        # Single-pane detached/reattach placeholder tab closes immediately
        first_ws_meta = shpool_state.get_workspace_for_window(live_ws[0])
        if (first_ws_meta and first_ws_meta.get('detached')) or all(registry.is_placeholder_window(w) for w in live_ws):
            with suppress(Exception):
                if hasattr(boss, 'close_windows_no_confirm'):
                    boss.close_windows_no_confirm(live_ws)
                else:
                    for w in live_ws:
                        boss.close_window_no_confirm(w)
            return

        os_wid_cur = (
            shpool_state.os_window_id_for_window(live_ws[0])
            or getattr(boss.active_tab_manager, 'os_window_id', None)
        )
        ws_meta = None
        pin_icon = ''
        remote_by_host: dict[str, list[str]] = {}
        for w in live_ws:
            uv_w = getattr(w, 'user_vars', None) or {}
            if not pin_icon:
                pin_icon = (uv_w.get('pin_icon') or '').strip()
            if ws_meta is None:
                ws_meta = shpool_state.get_workspace_for_window(w)
            w_ctx = shpool_state.detect_remote_context(w)
            p_host = ((ws_meta.get('host') if ws_meta else None) or w_ctx.get('host') or '').strip()
            p_sess = (w_ctx.get('session') or '').strip()
            if p_host and p_sess:
                remote_by_host.setdefault(p_host, [])
                if p_sess not in remote_by_host[p_host]:
                    remote_by_host[p_host].append(p_sess)

        pane_count = len(live_ws)
        pane_word = 'pane' if pane_count == 1 else 'panes'
        pin_prefix = f'PINNED ({pin_icon}) — ' if pin_icon else ''
        win_ids = [w.id for w in live_ws]

        if ws_meta and remote_by_host:
            sname = ws_meta.get('session_name') or shpool_state.make_kitty_session_name(ws_meta['host'], ws_meta['ws_id'])
            tm_cur = boss.os_window_map.get(os_wid_cur) if os_wid_cur is not None else None
            ws_tabs_count = 0
            if tm_cur is not None:
                for t_cand in getattr(tm_cur, 'tabs', ()):
                    if any(
                        not getattr(w, 'destroyed', False) and shpool_state.window_session_name(w) == sname
                        for w in getattr(t_cand, 'windows', ())
                    ):
                        ws_tabs_count += 1
            ws_label = ws_meta.get('ws_name') or ws_meta['ws_id']
            host_disp = mux_config.display_host_alias(ws_meta['host'])
            if ws_tabs_count <= 1:
                msg = f"{pin_prefix}Close final tab ({pane_count} {pane_word}) and DELETE workspace '{ws_label}' on {host_disp}?"
            else:
                msg = f"{pin_prefix}Close tab ({pane_count} {pane_word}) and kill remote shell(s) in '{ws_label}' ({host_disp})?"
            confirm_title = 'Close Pinned Tab' if pin_icon else 'Close Workspace Tab'
        else:
            t_label = (getattr(cur_tab, 'name', '') or getattr(cur_tab, 'title', '') or 'tab').strip()
            msg = f"{pin_prefix}Close tab '{t_label}' ({pane_count} {pane_word})?"
            confirm_title = 'Close Pinned Tab' if pin_icon else 'Close Tab'

        def _on_confirm_tab(confirmed: bool) -> None:
            if not confirmed:
                return
            # P0-3 #7.12: Only kill remote shells for workspace tabs (owner-gated);
            # non-workspace tabs detach cleanly, consistent with close_pane.
            if not ws_meta or not remote_by_host:
                targets = [boss.window_id_map[wid] for wid in win_ids if wid in boss.window_id_map]
                if targets:
                    with suppress(Exception):
                        if hasattr(boss, 'close_windows_no_confirm'):
                            boss.close_windows_no_confirm(targets)
                        else:
                            for w_t in targets:
                                boss.close_window_no_confirm(w_t)
                return

            ws_id_k = ws_meta['ws_id']
            ws_cid_k = ws_meta['client_id']

            def _kill_worker() -> list[str]:
                errs: list[str] = []
                for h, sess_list in remote_by_host.items():
                    ok, _data, err = shpool_mux.kill_workspace_panes(h, ws_id_k, sess_list, ws_cid_k)
                    if not ok and err:
                        errs.append(f'{h}: {err}')
                return errs

            def _on_kill_done(errs: Any, exc: BaseException | None) -> None:
                targets = [boss.window_id_map[wid] for wid in win_ids if wid in boss.window_id_map]
                if targets:
                    with suppress(Exception):
                        if hasattr(boss, 'close_windows_no_confirm'):
                            boss.close_windows_no_confirm(targets)
                        else:
                            for w_t in targets:
                                boss.close_window_no_confirm(w_t)
                err_list = list(errs or ())
                if exc is not None:
                    err_list.append(str(exc))
                if err_list:
                    _notify(boss, target_window_id, 'Close tab warning', '; '.join(err_list))

            mainthread.run_async(_kill_worker, _on_kill_done, name='kitty-mux-kill-tab')

        boss.confirm(msg, _on_confirm_tab, window=window, title=confirm_title)
        return

    if action == 'close_pane':
        if window is None:
            return
        from kitty_mux import mainthread, registry
        os_wid_cur = shpool_state.os_window_id_for_window(window) or getattr(boss.active_tab_manager, 'os_window_id', None)
        ws_meta = shpool_state.get_workspace_for_window(window)
        uv = getattr(window, 'user_vars', None) or {}
        if registry.is_placeholder_window(window) or (ws_meta and ws_meta.get('detached')):
            boss.close_window_no_confirm(window)
            return
        pin_icon = (uv.get('pin_icon') or '').strip()
        if not ws_meta:
            if pin_icon:
                win_id = window.id

                def _on_confirm_pinned_local(confirmed: bool) -> None:
                    if not confirmed:
                        return
                    w_target = boss.window_id_map.get(win_id)
                    if w_target is not None:
                        with suppress(Exception):
                            if hasattr(boss, 'close_windows_no_confirm'):
                                boss.close_windows_no_confirm([w_target])
                            else:
                                boss.close_window_no_confirm(w_target)

                boss.confirm(
                    f'Close pinned tab ({pin_icon})?',
                    _on_confirm_pinned_local,
                    window=window,
                    title='Close Pinned Tab',
                )
                return
            boss.close_window_with_confirmation()
            return

        sname = ws_meta.get('session_name') or shpool_state.make_kitty_session_name(ws_meta['host'], ws_meta['ws_id'])
        w_ctx = shpool_state.detect_remote_context(window)
        p_host = (ws_meta.get('host') or w_ctx.get('host') or '').strip()
        p_sess = (w_ctx.get('session') or '').strip()
        if not p_host or not p_sess:
            if pin_icon:
                win_id = window.id

                def _on_confirm_pinned_unmanaged(confirmed: bool) -> None:
                    if not confirmed:
                        return
                    w_target = boss.window_id_map.get(win_id)
                    if w_target is not None:
                        with suppress(Exception):
                            if hasattr(boss, 'close_windows_no_confirm'):
                                boss.close_windows_no_confirm([w_target])
                            else:
                                boss.close_window_no_confirm(w_target)

                boss.confirm(
                    f'Close pinned tab ({pin_icon})?',
                    _on_confirm_pinned_unmanaged,
                    window=window,
                    title='Close Pinned Tab',
                )
                return
            boss.close_window_with_confirmation()
            return

        tm_cur = boss.os_window_map.get(os_wid_cur) if os_wid_cur is not None else None
        total_panes = 0
        if tm_cur is not None:
            for t in getattr(tm_cur, 'tabs', ()):
                for w in getattr(t, 'windows', ()):
                    if getattr(w, 'destroyed', False):
                        continue
                    if shpool_state.window_session_name(w) != sname:
                        continue
                    total_panes += 1

        ws_label = ws_meta.get('ws_name') or ws_meta['ws_id']
        pin_prefix = f'PINNED ({pin_icon}) — ' if pin_icon else ''
        if total_panes <= 1:
            msg = f"{pin_prefix}Close final pane and DELETE workspace '{ws_label}' on {p_host}?"
        else:
            msg = f"{pin_prefix}Close pane and kill remote shell in workspace '{ws_label}' ({p_host})?"

        win_id = window.id

        def _on_confirm_pane(confirmed: bool) -> None:
            if not confirmed:
                return

            ws_id_kp = ws_meta['ws_id']
            ws_cid_kp = ws_meta['client_id']

            def _on_kill_pane_done(res: Any, exc: BaseException | None) -> None:
                w_target = boss.window_id_map.get(win_id)
                if w_target is not None:
                    with suppress(Exception):
                        boss.close_window_no_confirm(w_target)
                err_msg = ''
                if exc is not None:
                    err_msg = str(exc)
                elif isinstance(res, tuple) and not res[0] and len(res) > 2 and res[2]:
                    err_msg = str(res[2])
                if err_msg:
                    _notify(boss, target_window_id, f'Kill pane warning ({p_host})', err_msg)

            mainthread.run_async(
                lambda: shpool_mux.kill_workspace_panes(p_host, ws_id_kp, [p_sess], ws_cid_kp),
                _on_kill_pane_done,
                name=f'kitty-mux-kill-pane-{p_host}',
            )

        confirm_title = 'Close Pinned Tab' if pin_icon else 'Close Workspace Pane'
        boss.confirm(msg, _on_confirm_pane, window=window, title=confirm_title)
        return

    # Smart local/remote tab & split actions
    if action in ('new_tab', 'vsplit', 'hsplit', 'split', 'split_full'):
        os_wid_cur = shpool_state.os_window_id_for_window(window) or getattr(boss.active_tab_manager, 'os_window_id', None)
        ws_meta = shpool_state.get_workspace_for_window(window)
        if ws_meta and ws_meta.get('detached'):
            return
        ws_sname = (
            ws_meta.get('session_name') or shpool_state.make_kitty_session_name(ws_meta['host'], ws_meta['ws_id'])
            if ws_meta
            else None
        )

        ctx = shpool_state.detect_remote_context(window)
        host = (ws_meta['host'] if ws_meta else None) or ctx['host']
        cwd = ctx['cwd']

        if action == 'new_tab':
            if ws_meta and os_wid_cur is not None:
                seq = shpool_state.allocate_next_pane_seq(os_wid_cur, session_name=ws_sname)
                sess = shpool_mux.make_pty_name(ws_meta['ws_id'], seq)
                _launch_remote_shpool(
                    boss,
                    ws_meta['host'],
                    sess,
                    cwd,
                    'tab',
                    ws_id=ws_meta['ws_id'],
                    ws_name=ws_meta.get('ws_name'),
                    client_id=ws_meta.get('client_id'),
                )
            elif host:
                open_sessions = _collect_open_sessions_for_host(boss, host)
                sess = shpool_state.next_unique_session_name(host, open_sessions)
                _launch_remote_shpool(boss, host, sess, cwd, 'tab')
            else:
                boss.launch('--type=tab', '--cwd=current', '--add-to-session=.')
            return

        direction = (args[2] if len(args) > 2 else '').lower()
        if action in ('split', 'split_full'):
            axis = 'vsplit' if direction in ('left', 'right') else 'hsplit'
        else:
            axis = action

        if tab is not None:
            with suppress(Exception):
                tab.goto_layout('splits')

        if not host:
            boss.launch(f'--location={axis}', '--cwd=current', '--add-to-session=.')
        elif ws_meta and os_wid_cur is not None:
            seq = shpool_state.allocate_next_pane_seq(os_wid_cur, session_name=ws_sname)
            sess = shpool_mux.make_pty_name(ws_meta['ws_id'], seq)
            _launch_remote_shpool(
                boss,
                ws_meta['host'],
                sess,
                cwd,
                'window',
                location=axis,
                ws_id=ws_meta['ws_id'],
                ws_name=ws_meta.get('ws_name'),
                client_id=ws_meta.get('client_id'),
            )
        else:
            open_sessions = _collect_open_sessions_for_host(boss, host)
            sess = shpool_state.next_unique_session_name(host, open_sessions)
            _launch_remote_shpool(boss, host, sess, cwd, 'window', location=axis)

        if tab is not None:
            if action == 'split' and direction in ('left', 'up'):
                with suppress(Exception):
                    tab.layout_action('rotate', ('180',))
            elif action == 'split_full' and direction in ('left', 'right', 'up', 'down'):
                edge = {'up': 'top', 'down': 'bottom'}.get(direction, direction)
                with suppress(Exception):
                    tab.layout_action('move_to_screen_edge', (edge,))
        return

    # Delegate unknown actions to external plugins in ~/.config/kitty/kitty_mux.d/*.py
    if mux_plugins.dispatch_action(action, args, target_window_id, boss):
        return

    log_error(f'kitty_mux: unknown action {action!r}')
