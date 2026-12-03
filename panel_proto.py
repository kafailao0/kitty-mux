"""Shared floating panel protocol & lifecycle helpers for Kitty ``kitten panel`` popups (P1-6 / S-2).

Consolidates the duplicated panel management between ``kmux`` (``pick`` / ``find_tab``) and
``hotkeys_panel`` (``hotkeys``):
  - Package-wide mtime fingerprint (``package_mtime_token``) so editing ANY ``kitty_mux/*.py``
    module cleanly restarts stale persistent panels on next toggle.
  - Socket-verified liveness (``probe_rc_sock`` / ``send_panel_rc``): verifies the panel owns
    ``rc_sock`` BEFORE signalling or managing it, and uses RC ``close-window`` / ``resize-os-window``
    instead of blindly calling ``os.kill`` on an unverified recycled PID!
  - Shared centered macOS/Linux placement calculation and focus-restore watcher timer.
"""

from __future__ import annotations

from contextlib import suppress
import ctypes
import glob
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from typing import Any

from . import json_store
from . import paths

_PKG_DIR = os.path.dirname(os.path.realpath(__file__))

HOTKEYS_PANEL_LINES = 34
HOTKEYS_PANEL_COLUMNS = 118
SP_PANEL_LINES = 40
SP_PANEL_COLUMNS = 82
TAB_FINDER_LINES = 28
TAB_FINDER_COLUMNS = 76

_SP_PANEL_FILES: tuple[str, ...] = (
    'kmux.py',
    'kmux_render.py',
    'kmux_tree.py',
    'tab_model.py',
    'var_schema.py',
    'panel_proto.py',
    'tui_term.py',
    'mux.py',
    'state.py',
    'registry.py',
    'remote_context.py',
    'manifest.py',
    'config.py',
    'json_store.py',
    'paths.py',
    'ssh_util.py',
    'zmx.py',
)
_HOTKEYS_PANEL_FILES: tuple[str, ...] = (
    'hotkeys_panel.py',
    'panel_proto.py',
    'tui_term.py',
    'config.py',
    'paths.py',
)

# Cached last applied os-panel geometry per rc_sock so repeated opens on the same
# OS window/mode skip redundant AppKit resize RPCs + SIGWINCH reflows.
_LAST_PANEL_GEOMETRY: dict[str, tuple[str, ...]] = {}
_CG_LIB_CACHE: Any = None
_CG_LIB_INIT = False


def find_kitten() -> str:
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


def find_python() -> str:
    if sys.platform == 'darwin' and os.path.exists('/usr/bin/python3'):
        return '/usr/bin/python3'
    return shutil.which('python3') or '/usr/bin/python3'


def resolve_popup_conf(config_dir: str = '') -> str:
    if config_dir:
        user_conf = os.path.join(config_dir, 'popup.conf')
        if os.path.exists(user_conf):
            return user_conf
    return os.path.join(_PKG_DIR, 'popup.conf')


def package_mtime_token(pkg_dir: str | None = None, *, files: tuple[str, ...] | None = None) -> float:
    """Return max mtime across ``files`` (or all ``*.py`` files) in ``kitty_mux`` (P1-6)."""
    root = pkg_dir or _PKG_DIR
    best = 0.0
    targets = [os.path.join(root, name) for name in files] if files else glob.glob(os.path.join(root, '*.py'))
    for path in targets:
        with suppress(OSError):
            mt = os.path.getmtime(path)
            if mt > best:
                best = mt
    return best


def is_panel_stale(pid_file: str, pkg_dir: str | None = None, *, files: tuple[str, ...] | None = None) -> bool:
    """Return True if any relevant ``kitty_mux/*.py`` file is newer than ``pid_file``."""
    try:
        pid_mt = os.path.getmtime(pid_file)
    except OSError:
        return True
    return package_mtime_token(pkg_dir, files=files) > pid_mt


def probe_rc_sock(rc_sock: str, timeout: float = 0.25) -> bool:
    """Return True iff ``rc_sock`` exists and accepts a Unix stream connection (P1-6)."""
    if not rc_sock or not os.path.exists(rc_sock):
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(rc_sock)
        return True
    except OSError:
        return False


def send_panel_rc(
    rc_sock: str,
    cmd: str,
    payload: dict[str, Any] | None = None,
    no_response: bool = False,
    *,
    timeout: float = 0.8,
) -> dict[str, Any] | None:
    if not rc_sock or not os.path.exists(rc_sock):
        return None
    try:
        from kitty.constants import version as kitty_ver
        ver_list = list(kitty_ver[:3])
    except Exception:
        ver_list = [0, 51, 0]
    req: dict[str, Any] = {'cmd': cmd, 'version': ver_list}
    if payload:
        req['payload'] = payload
    if no_response:
        req['no_response'] = True
    frame = b'\x1bP@kitty-cmd' + json.dumps(req, separators=(',', ':')).encode('utf-8') + b'\x1b\\'
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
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


def cleanup_panel_files(paths_to_remove: list[str] | tuple[str, ...]) -> None:
    for p in paths_to_remove:
        if not p:
            continue
        with suppress(OSError):
            if os.path.exists(p):
                os.unlink(p)


def _read_verified_panel_pid(pid_file: str, rc_sock: str, *, use_persistent: bool) -> int | None:
    """Return panel PID ONLY when verified live via ``rc_sock`` (for persistent panels) or pid_file."""
    if not os.path.exists(pid_file):
        return None
    try:
        with open(pid_file, encoding='utf-8') as f:
            cand_pid = int(f.read().strip())
    except (OSError, ValueError):
        cleanup_panel_files([pid_file])
        return None
    if cand_pid <= 1:
        cleanup_panel_files([pid_file])
        return None
    if use_persistent:
        # P1-6: Never trust PID alone on persistent panels — verify ownership via rc_sock connect!
        if not probe_rc_sock(rc_sock):
            cleanup_panel_files([pid_file, rc_sock])
            _LAST_PANEL_GEOMETRY.pop(rc_sock, None)
            return None
        return cand_pid
    try:
        os.kill(cand_pid, 0)
        return cand_pid
    except OSError:
        cleanup_panel_files([pid_file])
        return None


def _close_verified_panel(panel_pid: int, pid_file: str, rc_sock: str, *, use_persistent: bool) -> None:
    """Close a verified panel cleanly via rc_sock first, falling back to SIGTERM only if rc_sock proved liveness."""
    closed_via_rc = False
    if use_persistent and probe_rc_sock(rc_sock):
        res = send_panel_rc(rc_sock, 'close-window', {'match': 'all'}, no_response=True)
        closed_via_rc = bool(res and res.get('ok'))
    if not closed_via_rc:
        # Only signal if verified above (or non-persistent Linux popup)
        with suppress(OSError):
            os.kill(panel_pid, signal.SIGTERM)
    deadline = time.monotonic() + 0.4
    while time.monotonic() < deadline:
        if use_persistent:
            if not probe_rc_sock(rc_sock, timeout=0.05):
                break
        else:
            try:
                os.kill(panel_pid, 0)
            except OSError:
                break
        time.sleep(0.03)
    cleanup_panel_files([pid_file, rc_sock])
    _LAST_PANEL_GEOMETRY.pop(rc_sock, None)


def close_panel_if_live(kind: str, kitty_pid: int) -> None:
    """Safely close a persistent/non-persistent floating panel on Kitty quit using rc_sock verification."""
    pdict = paths.panel_paths(kind, kitty_pid)
    pid_file = pdict.get('pid', '')
    rc_sock = pdict.get('rc_sock', '')
    use_persistent = bool(rc_sock and sys.platform == 'darwin')
    panel_pid = _read_verified_panel_pid(pid_file, rc_sock, use_persistent=use_persistent)
    if panel_pid is not None:
        _close_verified_panel(panel_pid, pid_file, rc_sock, use_persistent=use_persistent)
    cleanup_panel_files(list(pdict.values()))


# --- macOS centered placement & Kitty focus watcher ---

class _CGPoint(ctypes.Structure):
    _fields_ = [('x', ctypes.c_double), ('y', ctypes.c_double)]


class _CGSize(ctypes.Structure):
    _fields_ = [('width', ctypes.c_double), ('height', ctypes.c_double)]


class _CGRect(ctypes.Structure):
    _fields_ = [('origin', _CGPoint), ('size', _CGSize)]


def _get_cg_lib() -> Any:
    global _CG_LIB_CACHE, _CG_LIB_INIT
    if _CG_LIB_INIT:
        return _CG_LIB_CACHE
    _CG_LIB_INIT = True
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
        _CG_LIB_CACHE = cg
    except Exception:
        _CG_LIB_CACHE = None
    return _CG_LIB_CACHE


def _get_display_info_for_point(cx: float, cy: float) -> tuple[float, float, float, float, float, str] | None:
    cg = _get_cg_lib()
    if cg is None:
        return None
    try:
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


def restore_focus_os_window(target_os_wid: int | None) -> None:
    if target_os_wid is None:
        return
    try:
        from kitty.fast_data_types import add_timer, current_focused_os_window_id, focus_os_window
    except ImportError:
        return
    with suppress(Exception):
        focus_os_window(target_os_wid)

    def _recheck(_tid: int) -> None:
        with suppress(Exception):
            if current_focused_os_window_id() != target_os_wid:
                focus_os_window(target_os_wid)

    with suppress(Exception):
        add_timer(_recheck, 0.06, False)


def stop_focus_watcher(boss: Any, attr_name: str) -> None:
    prev_tid = getattr(boss, attr_name, None)
    if prev_tid is not None:
        with suppress(Exception):
            from kitty.fast_data_types import remove_timer
            remove_timer(prev_tid)
        setattr(boss, attr_name, None)


def start_focus_watcher(
    boss: Any,
    attr_name: str,
    visible_flag: str,
    target_os_wid: int | None,
    *,
    handle_opened_token: bool = False,
) -> None:
    stop_focus_watcher(boss, attr_name)
    try:
        from kitty.fast_data_types import add_timer, remove_timer
    except ImportError:
        return
    started_t = time.monotonic()

    def _tick(tid: int) -> None:
        if not os.path.exists(visible_flag):
            with suppress(Exception):
                remove_timer(tid)
            if getattr(boss, attr_name, None) == tid:
                setattr(boss, attr_name, None)
            restore_focus_os_window(target_os_wid)
            return
        if handle_opened_token:
            state_txt = ''
            with suppress(OSError):
                with open(visible_flag, encoding='utf-8') as f:
                    state_txt = f.read().strip()
            if state_txt == 'opened':
                with suppress(Exception):
                    remove_timer(tid)
                if getattr(boss, attr_name, None) == tid:
                    setattr(boss, attr_name, None)
                cleanup_panel_files([visible_flag])
                return
        if (time.monotonic() - started_t) > 600.0:
            with suppress(Exception):
                remove_timer(tid)
            if getattr(boss, attr_name, None) == tid:
                setattr(boss, attr_name, None)

    setattr(boss, attr_name, add_timer(_tick, 0.04, True))


def compute_centered_panel_placement(
    boss: Any,
    panel_columns: int,
    panel_lines: int,
    window: Any = None,
) -> tuple[int | None, dict[str, Any]]:
    try:
        from kitty.fast_data_types import current_focused_os_window_id, get_os_window_size
        try:
            from kitty.fast_data_types import get_os_window_geometry
        except ImportError:
            get_os_window_geometry = None
    except ImportError:
        return (None, {'edge': 'center-sized'})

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
        tm = getattr(boss, 'active_tab_manager', None)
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
        dx, dy, dw, _dh, dscale, out_name = disp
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


def _build_panel_base_cmd(
    *,
    panel_group: str,
    placement: dict[str, Any],
    panel_lines: int,
    panel_cols: int,
    rc_sock: str,
    popup_conf: str,
    use_persistent: bool,
) -> list[str]:
    cmd = [find_kitten(), 'panel']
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
    if popup_conf and os.path.exists(popup_conf):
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
    return cmd


def _toggle_or_show_existing_panel(
    boss: Any,
    *,
    panel_pid: int,
    rc_sock: str,
    visible_flag: str,
    vis_token: str,
    placement: dict[str, Any],
    panel_lines: int,
    panel_cols: int,
    os_wid: int | None,
    watcher_attr: str,
    handle_opened_token: bool,
    on_before_show: Any = None,
) -> bool:
    """Toggle hide or reposition+show an already-verified persistent panel. Returns True if handled."""
    if os.path.exists(visible_flag):
        shown_tok = ''
        with suppress(OSError):
            with open(visible_flag, encoding='utf-8') as f:
                shown_tok = f.read().strip()
        if shown_tok == vis_token:
            stop_focus_watcher(boss, watcher_attr)
            send_panel_rc(rc_sock, 'resize-os-window', {'action': 'hide'}, no_response=False)
            cleanup_panel_files([visible_flag])
            restore_focus_os_window(os_wid)
            return True

    if callable(on_before_show):
        on_before_show()

    # Write visible_flag atomically BEFORE waking the panel via SIGUSR1 so `kmux.py`'s
    # `reload_for_wake()` always reads the calling `os_wid` on the very first refresh.
    with suppress(OSError):
        tmp_vis = f'{visible_flag}.tmp.{os.getpid()}'
        with open(tmp_vis, 'w', encoding='utf-8') as f:
            f.write(vis_token)
        os.replace(tmp_vis, visible_flag)

    # Wake the already-verified panel process BEFORE showing so it loads the fresh payload
    # and writes its new frame into the PTY in parallel with Kitty unhiding the window.
    with suppress(OSError):
        os.kill(panel_pid, signal.SIGUSR1)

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

    geom_key = tuple(os_panel_opts)
    r1_ok = True
    if _LAST_PANEL_GEOMETRY.get(rc_sock) != geom_key:
        r1 = send_panel_rc(
            rc_sock,
            'resize-os-window',
            {'action': 'os-panel', 'incremental': True, 'os_panel': os_panel_opts},
        )
        r1_ok = bool(r1 and r1.get('ok'))
        if r1_ok:
            _LAST_PANEL_GEOMETRY[rc_sock] = geom_key

    r2 = send_panel_rc(rc_sock, 'resize-os-window', {'action': 'show'}) if r1_ok else None
    if r1_ok and r2 and r2.get('ok'):
        start_focus_watcher(boss, watcher_attr, visible_flag, os_wid, handle_opened_token=handle_opened_token)
        return True
    cleanup_panel_files([visible_flag])
    _LAST_PANEL_GEOMETRY.pop(rc_sock, None)
    return False


def _resolve_kitty_listen_sock(boss: Any, kpid: int) -> str:
    kitty_sock = getattr(boss, 'listening_on', '') or ''
    if kitty_sock:
        return kitty_sock
    xdg_rt = os.environ.get('XDG_RUNTIME_DIR', '')
    candidates = [f'/tmp/kitty-{kpid}']
    if xdg_rt:
        candidates.extend([f'{xdg_rt}/kitty-{kpid}', f'{xdg_rt}/kitty'])
    for cand_sock in candidates:
        if os.path.exists(cand_sock):
            return f'unix:{cand_sock}'
    return ''


def prewarm_sp_panel(
    boss: Any,
    *,
    config_dir: str = '',
    replace_stale: bool = False,
) -> bool:
    """Pre-warm the persistent macOS kmux floating panel hidden so first Cmd+F / Cmd+S is instant."""
    if sys.platform != 'darwin' or boss is None:
        return False
    from . import registry

    kpid = os.getpid()
    kitty_sock = _resolve_kitty_listen_sock(boss, kpid)
    if not kitty_sock:
        return False
    paths.ensure_state_dir()
    sp_paths = paths.panel_paths('sp', kpid)
    pid_file = sp_paths['pid']
    rc_sock = sp_paths['rc_sock']
    visible_flag = sp_paths['visible']
    host_file = sp_paths['host']
    tabs_file = sp_paths['tabs']

    panel_pid = _read_verified_panel_pid(pid_file, rc_sock, use_persistent=True)
    if panel_pid is not None:
        if not replace_stale or not is_panel_stale(pid_file, files=_SP_PANEL_FILES):
            return True
        if os.path.exists(visible_flag):
            return True
        _close_verified_panel(panel_pid, pid_file, rc_sock, use_persistent=True)

    registry_file = ''
    registry_token = ''
    with suppress(Exception):
        registry_file = registry.get_registry_snapshot_path()
        registry_token = registry.get_session_token()

    popup_conf = resolve_popup_conf(config_dir)
    kmux_script = os.path.join(_PKG_DIR, 'kmux.py')
    python_bin = find_python()
    panel_group = f'kitty-sp-panel-{kpid}'
    panel_cols = TAB_FINDER_COLUMNS
    panel_lines = TAB_FINDER_LINES
    _os_wid, placement = compute_centered_panel_placement(boss, panel_cols, panel_lines)

    cleanup_panel_files([rc_sock, visible_flag])
    json_store.atomic_write_json(tabs_file, [])
    with suppress(OSError):
        with open(host_file, 'w', encoding='utf-8') as f:
            f.write('__TABS__')

    cmd = _build_panel_base_cmd(
        panel_group=panel_group,
        placement=placement,
        panel_lines=panel_lines,
        panel_cols=panel_cols,
        rc_sock=rc_sock,
        popup_conf=popup_conf,
        use_persistent=True,
    )
    cmd.append('--start-as-hidden')
    cmd.extend([
        python_bin,
        kmux_script,
        '--os-window',
        '--kitty-to', kitty_sock,
        '--parent-kitty-pid', str(kpid),
        '--pid-file', pid_file,
        '--visible-flag', visible_flag,
        '--rc-sock', rc_sock,
        '--host-file', host_file,
        '--tabs-file', tabs_file,
        '--registry-file', registry_file,
        '--registry-token', registry_token,
    ])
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
    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        _LAST_PANEL_GEOMETRY[rc_sock] = tuple(os_panel_opts)
        return True
    except Exception:
        return False


def open_sp_panel(
    boss: Any,
    window: Any = None,
    *,
    panel_mode: str = 'tree',
    pick_host: str = '',
    tabs_snapshot: list[dict[str, Any]] | None = None,
    join_src_wid: int = 0,
    join_src_label: str = '',
    config_dir: str = '',
) -> None:
    """Open, toggle, or switch mode on the single persistent kmux floating panel."""
    from . import registry

    is_tabs = panel_mode == 'tabs'
    is_join_pane = panel_mode == 'join_pane'
    is_tab_picker = is_tabs or is_join_pane
    registry_file = ''
    registry_token = ''
    with suppress(Exception):
        # Tab-picker modes (Cmd+F / Cmd+M t) render strictly from tabs_snapshot; skip synchronous registry disk flush.
        if not is_tab_picker:
            registry.flush_registry_snapshot(force=True)
        registry_file = registry.get_registry_snapshot_path()
        registry_token = registry.get_session_token()

    popup_conf = resolve_popup_conf(config_dir)
    kmux_script = os.path.join(_PKG_DIR, 'kmux.py')
    python_bin = find_python()
    kpid = os.getpid()

    kitty_sock = _resolve_kitty_listen_sock(boss, kpid)

    if kitty_sock:
        paths.ensure_state_dir()
        panel_group = f'kitty-sp-panel-{kpid}'
        sp_paths = paths.panel_paths('sp', kpid)
        pid_file = sp_paths['pid']
        rc_sock = sp_paths['rc_sock']
        visible_flag = sp_paths['visible']
        host_file = sp_paths['host']
        tabs_file = sp_paths['tabs']
        use_persistent = sys.platform == 'darwin'

        panel_pid = _read_verified_panel_pid(pid_file, rc_sock, use_persistent=use_persistent)
        if panel_pid is not None and is_panel_stale(pid_file, files=_SP_PANEL_FILES):
            _close_verified_panel(panel_pid, pid_file, rc_sock, use_persistent=use_persistent)
            panel_pid = None

        panel_cols = TAB_FINDER_COLUMNS if is_tab_picker else SP_PANEL_COLUMNS
        panel_lines = TAB_FINDER_LINES if is_tab_picker else SP_PANEL_LINES
        os_wid, placement = compute_centered_panel_placement(boss, panel_cols, panel_lines, window=window)
        os_wid_str = str(os_wid or '')
        vis_token = f'{os_wid_str}:join_pane' if is_join_pane else (f'{os_wid_str}:tabs' if is_tabs else os_wid_str)

        def _write_panel_payload() -> None:
            if is_join_pane:
                json_store.atomic_write_json(tabs_file, tabs_snapshot or [])
                with suppress(OSError):
                    with open(host_file, 'w', encoding='utf-8') as f:
                        f.write(f'__JOIN_PANE__:{int(join_src_wid)}:{join_src_label}')
            elif is_tabs:
                json_store.atomic_write_json(tabs_file, tabs_snapshot or [])
                with suppress(OSError):
                    with open(host_file, 'w', encoding='utf-8') as f:
                        f.write('__TABS__')
            else:
                with suppress(OSError):
                    with open(host_file, 'w', encoding='utf-8') as f:
                        f.write(pick_host or '')

        if not use_persistent and panel_pid is not None:
            stop_focus_watcher(boss, '_sp_focus_timer_id')
            _close_verified_panel(panel_pid, pid_file, rc_sock, use_persistent=False)
            cleanup_panel_files([visible_flag])
            restore_focus_os_window(os_wid)
            return

        if use_persistent and panel_pid is not None:
            if _toggle_or_show_existing_panel(
                boss,
                panel_pid=panel_pid,
                rc_sock=rc_sock,
                visible_flag=visible_flag,
                vis_token=vis_token,
                placement=placement,
                panel_lines=panel_lines,
                panel_cols=panel_cols,
                os_wid=os_wid,
                watcher_attr='_sp_focus_timer_id',
                handle_opened_token=True,
                on_before_show=_write_panel_payload,
            ):
                return
            _close_verified_panel(panel_pid, pid_file, rc_sock, use_persistent=True)

        cleanup_panel_files([rc_sock])
        _write_panel_payload()
        with suppress(OSError):
            with open(visible_flag, 'w', encoding='utf-8') as f:
                f.write(vis_token)
        start_focus_watcher(boss, '_sp_focus_timer_id', visible_flag, os_wid, handle_opened_token=True)

        cmd = _build_panel_base_cmd(
            panel_group=panel_group,
            placement=placement,
            panel_lines=panel_lines,
            panel_cols=panel_cols,
            rc_sock=rc_sock,
            popup_conf=popup_conf,
            use_persistent=use_persistent,
        )
        cmd.extend([
            python_bin,
            kmux_script,
            '--os-window',
            '--kitty-to', kitty_sock,
            '--parent-kitty-pid', str(kpid),
            '--pid-file', pid_file,
            '--visible-flag', visible_flag,
            '--rc-sock', rc_sock if use_persistent else '',
            '--host-file', host_file,
            '--tabs-file', tabs_file,
            '--registry-file', registry_file,
            '--registry-token', registry_token,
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
            with suppress(Exception):
                from kitty.utils import log_error
                log_error(f'kitty_mux kmux popup failed: {err}')

    # Fallback overlay when Kitty remote control socket is unavailable
    launch_args = [
        '--type=overlay',
        '--title=Goto Tab' if is_tabs else '--title=Workspaces',
        '--allow-remote-control',
        python_bin,
        kmux_script,
        '--os-window',
        '--registry-file', registry_file,
        '--registry-token', registry_token,
    ]
    if is_tabs:
        paths.ensure_state_dir()
        fb_paths = paths.panel_paths('sp', kpid)
        json_store.atomic_write_json(fb_paths['tabs'], tabs_snapshot or [])
        with suppress(OSError):
            with open(fb_paths['host'], 'w', encoding='utf-8') as hf:
                hf.write('__TABS__')
        launch_args.extend(['--host-file', fb_paths['host'], '--tabs-file', fb_paths['tabs']])
    elif pick_host:
        launch_args.append(pick_host)
    boss.launch(*launch_args)


def open_hotkeys_panel(boss: Any, config_dir: str = '') -> None:
    """Open or toggle the persistent hotkeys cheatsheet floating panel."""
    paths.ensure_state_dir()
    kpid = os.getpid()
    panel_group = f'kitty-hotkeys-panel-{kpid}'
    hk_paths = paths.panel_paths('hotkeys', kpid)
    pid_file = hk_paths['pid']
    rc_sock = hk_paths['rc_sock']
    visible_flag = hk_paths['visible']
    popup_conf = resolve_popup_conf(config_dir)
    hotkeys_script = os.path.join(_PKG_DIR, 'hotkeys_panel.py')
    python_bin = find_python()
    use_persistent = sys.platform == 'darwin'

    panel_pid = _read_verified_panel_pid(pid_file, rc_sock, use_persistent=use_persistent)
    if panel_pid is not None and is_panel_stale(pid_file, files=_HOTKEYS_PANEL_FILES):
        _close_verified_panel(panel_pid, pid_file, rc_sock, use_persistent=use_persistent)
        panel_pid = None

    os_wid, placement = compute_centered_panel_placement(boss, HOTKEYS_PANEL_COLUMNS, HOTKEYS_PANEL_LINES)
    os_wid_str = str(os_wid or '')

    if not use_persistent and panel_pid is not None:
        stop_focus_watcher(boss, '_hotkeys_focus_timer_id')
        _close_verified_panel(panel_pid, pid_file, rc_sock, use_persistent=False)
        cleanup_panel_files([visible_flag])
        restore_focus_os_window(os_wid)
        return

    if use_persistent and panel_pid is not None:
        if _toggle_or_show_existing_panel(
            boss,
            panel_pid=panel_pid,
            rc_sock=rc_sock,
            visible_flag=visible_flag,
            vis_token=os_wid_str,
            placement=placement,
            panel_lines=HOTKEYS_PANEL_LINES,
            panel_cols=HOTKEYS_PANEL_COLUMNS,
            os_wid=os_wid,
            watcher_attr='_hotkeys_focus_timer_id',
            handle_opened_token=False,
        ):
            return
        _close_verified_panel(panel_pid, pid_file, rc_sock, use_persistent=True)

    cleanup_panel_files([rc_sock])
    with suppress(OSError):
        with open(visible_flag, 'w', encoding='utf-8') as f:
            f.write(os_wid_str)
    start_focus_watcher(boss, '_hotkeys_focus_timer_id', visible_flag, os_wid, handle_opened_token=False)

    cmd = _build_panel_base_cmd(
        panel_group=panel_group,
        placement=placement,
        panel_lines=HOTKEYS_PANEL_LINES,
        panel_cols=HOTKEYS_PANEL_COLUMNS,
        rc_sock=rc_sock,
        popup_conf=popup_conf,
        use_persistent=use_persistent,
    )
    cmd.extend([
        python_bin,
        hotkeys_script,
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
        with suppress(Exception):
            from kitty.utils import log_error
            log_error(f'kitty_mux hotkeys popup failed: {err}')
    boss.launch('--type=overlay', '--title=Kitty Hotkeys', python_bin, hotkeys_script)
