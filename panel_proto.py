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
import errno
import glob
import json
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from . import json_store
from . import paths

_PKG_DIR = os.path.dirname(os.path.realpath(__file__))

HOTKEYS_PANEL_LINES = 86
HOTKEYS_PANEL_COLUMNS = 136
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

# Cached last applied os-panel geometry & font size per rc_sock so repeated opens on the same
# OS window/mode skip redundant AppKit resize RPCs + SIGWINCH reflows.
_LAST_PANEL_GEOMETRY: dict[str, tuple[str, ...]] = {}
_LAST_PANEL_FONT_SIZE: dict[str, float] = {}
_CG_LIB_CACHE: Any = None
_CG_LIB_INIT = False


def get_kitty_font_size(
    boss: Any,
    *,
    os_wid: int | None = None,
    window: Any = None,
) -> float | None:
    """Return the active Kitty OS window's current font size in pts, or None outside Kitty."""
    try:
        from kitty import fast_data_types as fdt
    except ImportError:
        return None
    ow_id = os_wid or getattr(window or getattr(boss, 'active_window', None), 'os_window_id', None)
    if ow_id is None and boss is not None:
        ow_id = getattr(getattr(boss, 'active_tab_manager', None), 'os_window_id', None)
    for getter in (
        (lambda: fdt.os_window_font_size(ow_id)) if ow_id is not None else None,
        fdt.global_font_size,
        lambda: getattr(fdt.get_options(), 'font_size', 0.0),
    ):
        if getter is None:
            continue
        with suppress(Exception):
            val = float(getter() or 0.0)
            if val > 0.0:
                return round(val, 2)
    return None


def sync_panel_font_size(rc_sock: str, font_size: float | None) -> bool:
    """Push `set-font-size` when changed; returns True if caller must run non-incremental os-panel resize."""
    if not rc_sock or font_size is None or font_size <= 0.0:
        return False
    norm = round(float(font_size), 2)
    if _LAST_PANEL_FONT_SIZE.get(rc_sock) == norm:
        return False
    if send_panel_rc(rc_sock, 'set-font-size', {'size': norm, 'all': True}) is None:
        return False
    _LAST_PANEL_FONT_SIZE[rc_sock] = norm
    _LAST_PANEL_GEOMETRY.pop(rc_sock, None)
    time.sleep(0.05)
    return True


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
            _LAST_PANEL_FONT_SIZE.pop(rc_sock, None)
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
    _LAST_PANEL_FONT_SIZE.pop(rc_sock, None)


def close_panel_if_live(kind: str, kitty_pid: int) -> bool:
    """Safely close a persistent/non-persistent floating panel on Kitty quit using rc_sock verification.

    Returns True if a live panel was detected and closed.
    """
    pdict = paths.panel_paths(kind, kitty_pid)
    pid_file = pdict.get('pid', '')
    rc_sock = pdict.get('rc_sock', '')
    use_persistent = bool(rc_sock and sys.platform == 'darwin')
    panel_pid = _read_verified_panel_pid(pid_file, rc_sock, use_persistent=use_persistent)
    closed = False
    if panel_pid is not None:
        _close_verified_panel(panel_pid, pid_file, rc_sock, use_persistent=use_persistent)
        closed = True
    elif use_persistent and probe_rc_sock(rc_sock):
        # Panel RC socket is live even though pid_file is missing/unreadable; close via RC only.
        res = send_panel_rc(rc_sock, 'close-window', {'match': 'all'}, no_response=True)
        closed = bool(res and res.get('ok'))
        deadline = time.monotonic() + 0.4
        while time.monotonic() < deadline and probe_rc_sock(rc_sock, timeout=0.05):
            time.sleep(0.03)
    cleanup_panel_files(list(pdict.values()))
    _LAST_PANEL_GEOMETRY.pop(rc_sock, None)
    _LAST_PANEL_FONT_SIZE.pop(rc_sock, None)
    return closed


# --- Parent-Kitty exit watchdog & orphaned quick-access panel reaper ---

def infer_parent_kitty_pid(explicit_pid: int = 0, pid_file: str = '', rc_sock: str = '') -> int:
    """Resolve the owning Kitty PID from an explicit value or panel state filenames."""
    if explicit_pid > 1:
        return int(explicit_pid)
    for path in (pid_file, rc_sock):
        if not path:
            continue
        m = re.search(r'-(\d+)(?:\.(?:pid|sock))?$', os.path.basename(path))
        if m:
            cand = int(m.group(1))
            if cand > 1:
                return cand
    return 0


def _normalize_unix_sock_path(addr: str) -> str:
    s = (addr or '').strip()
    if not s:
        return ''
    if s.startswith('unix:'):
        s = s[5:]
    if s.startswith('@'):
        return ''
    return s if os.path.isabs(s) else ''


def is_parent_kitty_alive(
    parent_pid: int,
    *,
    kitty_sock: str = '',
    require_kitty_sock: bool = False,
) -> bool:
    """Return True if ``parent_pid`` appears alive (and its Kitty socket still exists when required)."""
    if parent_pid <= 1:
        return True
    try:
        os.kill(parent_pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return False
    if sys.platform.startswith('linux'):
        try:
            with open(f'/proc/{parent_pid}/stat', encoding='utf-8', errors='ignore') as f:
                stat_txt = f.read()
            rp = stat_txt.rfind(')')
            if rp != -1:
                rest = stat_txt[rp + 1 :].lstrip()
                if rest and rest[0] in ('Z', 'X', 'x'):
                    return False
        except FileNotFoundError:
            return False
        except OSError:
            pass
    if require_kitty_sock:
        sp = _normalize_unix_sock_path(kitty_sock)
        if sp and not os.path.exists(sp):
            return False
    return True


def close_self_panel_rc(rc_sock: str, *, extra_files: list[str] | tuple[str, ...] = ()) -> None:
    """Ask our own hosting ``kitty-quick-access`` panel window to close and remove state files."""
    if rc_sock and os.path.exists(rc_sock):
        send_panel_rc(rc_sock, 'close-window', {'match': 'all'}, no_response=True, timeout=0.2)
    cleanup_panel_files([rc_sock, *extra_files])
    _LAST_PANEL_GEOMETRY.pop(rc_sock, None)


class ParentExitWatchdog:
    """Watch an owning Kitty PID and invoke ``on_parent_dead`` immediately when it exits.

    Uses macOS/BSD ``kqueue`` ``EVFILT_PROC`` (``KQ_NOTE_EXIT``) for instant, zero-CPU
    kernel notifications (immune to PID reuse once attached), falling back to a lightweight
    polling thread on platforms without ``KQ_FILTER_PROC``.
    """

    def __init__(
        self,
        parent_pid: int,
        on_parent_dead: Callable[[], None],
        *,
        kitty_sock: str = '',
        poll_interval: float = 2.0,
    ) -> None:
        self.parent_pid = int(parent_pid)
        self._on_parent_dead = on_parent_dead
        self._kitty_sock = _normalize_unix_sock_path(kitty_sock)
        self._require_kitty_sock = bool(self._kitty_sock and os.path.exists(self._kitty_sock))
        self._poll_interval = max(0.05, float(poll_interval))
        self._lock = threading.Lock()
        self._stopped = False
        self._fired = False
        self._stop_ev = threading.Event()
        self._stop_r: int | None = None
        self._stop_w: int | None = None
        self._thread: threading.Thread | None = None
        self.active = False

    def _fire_once(self) -> None:
        with self._lock:
            if self._stopped or self._fired:
                return
            self._fired = True
        with suppress(Exception):
            self._on_parent_dead()

    def _close_stop_pipe(self) -> None:
        with self._lock:
            r_fd, w_fd = self._stop_r, self._stop_w
            self._stop_r = None
            self._stop_w = None
        for fd in (r_fd, w_fd):
            if fd is not None:
                with suppress(OSError):
                    os.close(fd)

    def _run_kqueue(self) -> bool:
        """Wait for ``parent_pid`` exit via ``kqueue`` ``EVFILT_PROC``. Returns True if handled."""
        if not (
            hasattr(select, 'kqueue')
            and hasattr(select, 'kevent')
            and hasattr(select, 'KQ_FILTER_PROC')
            and hasattr(select, 'KQ_NOTE_EXIT')
        ):
            return False
        if not is_parent_kitty_alive(
            self.parent_pid,
            kitty_sock=self._kitty_sock,
            require_kitty_sock=self._require_kitty_sock,
        ):
            self._fire_once()
            return True
        kq = None
        try:
            r_fd, w_fd = os.pipe()
            os.set_blocking(r_fd, False)
            os.set_blocking(w_fd, False)
            with self._lock:
                if self._stopped:
                    with suppress(OSError):
                        os.close(r_fd)
                    with suppress(OSError):
                        os.close(w_fd)
                    return True
                self._stop_r = r_fd
                self._stop_w = w_fd

            kq = select.kqueue()
            ev_stop = select.kevent(
                r_fd,
                filter=select.KQ_FILTER_READ,
                flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
            )
            kq.control([ev_stop], 0, 0)
            ev_proc = select.kevent(
                self.parent_pid,
                filter=select.KQ_FILTER_PROC,
                flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                fflags=select.KQ_NOTE_EXIT,
            )
            try:
                kq.control([ev_proc], 0, 0)
            except ProcessLookupError:
                self._fire_once()
                return True
            except OSError as exc:
                if exc.errno == errno.ESRCH:
                    self._fire_once()
                    return True
                return False

            while not self._stopped:
                try:
                    evs = kq.control(None, 2, None)
                except InterruptedError:
                    continue
                except OSError:
                    return False
                for ev in evs:
                    if ev.filter == select.KQ_FILTER_READ and ev.ident == r_fd:
                        return True
                    if ev.filter == select.KQ_FILTER_PROC and ev.ident == self.parent_pid:
                        self._fire_once()
                        return True
            return True
        except Exception:
            return False
        finally:
            if kq is not None:
                with suppress(OSError):
                    kq.close()
            self._close_stop_pipe()

    def _run_poll(self) -> None:
        while not self._stop_ev.is_set():
            if not is_parent_kitty_alive(
                self.parent_pid,
                kitty_sock=self._kitty_sock,
                require_kitty_sock=self._require_kitty_sock,
            ):
                self._fire_once()
                return
            self._stop_ev.wait(self._poll_interval)

    def _run(self) -> None:
        if self._run_kqueue():
            return
        self._run_poll()

    def start(self) -> 'ParentExitWatchdog':
        if self.parent_pid <= 1 or self.parent_pid == os.getpid():
            return self
        with self._lock:
            if self._stopped or self.active:
                return self
            self.active = True
        t = threading.Thread(
            target=self._run,
            name=f'kitty-parent-watch-{self.parent_pid}',
            daemon=True,
        )
        self._thread = t
        t.start()
        return self

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            w_fd = self._stop_w
        self._stop_ev.set()
        if w_fd is not None:
            with suppress(OSError):
                os.write(w_fd, b'1')
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=0.5)
        self._close_stop_pipe()


def start_parent_exit_watchdog(
    parent_pid: int,
    on_parent_dead: Callable[[], None],
    *,
    kitty_sock: str = '',
    poll_interval: float = 2.0,
) -> ParentExitWatchdog:
    """Create and start a ``ParentExitWatchdog`` for ``parent_pid``."""
    return ParentExitWatchdog(
        parent_pid,
        on_parent_dead,
        kitty_sock=kitty_sock,
        poll_interval=poll_interval,
    ).start()


def _list_user_processes() -> list[tuple[int, str]]:
    """Return ``(pid, command)`` rows for the current user's processes."""
    try:
        res = subprocess.run(
            ['ps', '-u', str(os.getuid()), '-o', 'pid=,command='],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
            check=False,
        )
    except Exception:
        return []
    if res.returncode != 0 or not res.stdout:
        return []
    rows: list[tuple[int, str]] = []
    for line in res.stdout.splitlines():
        s = line.strip()
        if not s:
            continue
        parts = s.split(None, 1)
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        rows.append((int(parts[0]), parts[1]))
    return rows


def reap_orphaned_panels(
    *,
    current_kitty_pid: int | None = None,
    kinds: tuple[str, ...] = ('sp', 'hotkeys'),
    scan_processes: bool = True,
    panel_group_prefixes: tuple[str, ...] = ('kitty-sp-panel-', 'kitty-hotkeys-panel-'),
) -> dict[str, int]:
    """Reap orphaned persistent ``kitty-quick-access`` / ``kitten panel`` processes and stale files.

    Safety invariants:
      - Never touches panels owned by ``current_kitty_pid`` or any still-alive Kitty PID.
      - State-dir sweep uses socket-verified ``close_panel_if_live`` (never blindly kills PIDs).
      - Process sweep is restricted to current UID and exact ``--instance-group=<prefix><dead_pid>``
        panel processes whose owning Kitty PID is confirmed dead (``ESRCH``).
    """
    my_pid = int(current_kitty_pid or os.getpid())
    reaped_panels = 0
    removed_files = 0

    # Pass 1: Sweep stale panel state files & live RC sockets in state_dir()
    state_root = paths.state_dir()
    if kinds and os.path.isdir(state_root):
        try:
            entries = os.listdir(state_root)
        except OSError:
            entries = []
        for kind in kinds:
            if kind == 'hotkeys':
                prefix = 'hotkeys-panel'
            elif kind == 'sp' or not kind:
                prefix = 'sp-panel'
            else:
                prefix = kind if kind.endswith('-panel') else f'{kind}-panel'
            pat = re.compile(
                r'^' + re.escape(prefix) + r'(?:-(?:rc|visible|host|tabs|ctx))?-(\d+)(?:\.(?:pid|sock|json))?\Z'
            )
            by_owner: dict[int, list[str]] = {}
            for name in entries:
                m = pat.match(name)
                if not m:
                    continue
                owner_pid = int(m.group(1))
                if owner_pid <= 1 or owner_pid == my_pid:
                    continue
                by_owner.setdefault(owner_pid, []).append(os.path.join(state_root, name))

            for owner_pid, matched_paths in by_owner.items():
                if not paths._pid_is_dead(owner_pid):
                    continue
                existing_before = [p for p in matched_paths if os.path.exists(p)]
                if close_panel_if_live(kind, owner_pid):
                    reaped_panels += 1
                cleanup_panel_files(matched_paths)
                for p in existing_before:
                    if not os.path.exists(p):
                        removed_files += 1

    # Pass 2: Reap any lingering kitty-quick-access / kitten panel processes whose owner Kitty died
    if scan_processes and panel_group_prefixes:
        grp_alt = '|'.join(re.escape(p) for p in panel_group_prefixes)
        grp_re = re.compile(r'--instance-group=(?:' + grp_alt + r')(\d+)(?:\s|\Z)')
        sock_re = re.compile(r'--listen-on=unix:(\S+)')
        for proc_pid, cmdline in _list_user_processes():
            if proc_pid <= 1 or proc_pid == my_pid:
                continue
            if 'kitty-quick-access' not in cmdline and 'kitten panel' not in cmdline:
                continue
            m_grp = grp_re.search(cmdline)
            if not m_grp:
                continue
            owner_pid = int(m_grp.group(1))
            if owner_pid <= 1 or owner_pid == my_pid:
                continue
            if not paths._pid_is_dead(owner_pid):
                continue

            sock_path = ''
            m_sock = sock_re.search(cmdline)
            if m_sock:
                sock_path = _normalize_unix_sock_path(m_sock.group(1))
            if sock_path and probe_rc_sock(sock_path):
                send_panel_rc(sock_path, 'close-window', {'match': 'all'}, no_response=True, timeout=0.25)
                deadline = time.monotonic() + 0.3
                while time.monotonic() < deadline and not paths._pid_is_dead(proc_pid):
                    time.sleep(0.03)
            if not paths._pid_is_dead(proc_pid):
                with suppress(OSError):
                    os.kill(proc_pid, signal.SIGTERM)
                deadline = time.monotonic() + 0.3
                while time.monotonic() < deadline and not paths._pid_is_dead(proc_pid):
                    time.sleep(0.03)
            reaped_panels += 1
            if sock_path and os.path.exists(sock_path) and paths._pid_is_dead(proc_pid):
                cleanup_panel_files([sock_path])
                removed_files += 1

    return {'reaped_panels': reaped_panels, 'removed_files': removed_files}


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
    font_size: float | None = None,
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
    if font_size is not None and font_size > 0.0:
        cmd.extend(['-o', f'font_size={round(float(font_size), 2):g}'])
    with suppress(Exception):
        from . import theme as mux_theme
        cmd.extend(mux_theme.panel_launch_overrides())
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

    # Keep persistent floating panel colors aligned with any manual theme override.
    with suppress(Exception):
        from . import theme as mux_theme
        if mux_theme.read_theme_pref() != mux_theme.AUTO:
            send_panel_rc(
                rc_sock,
                'set-colors',
                {
                    'colors': mux_theme.kitty_colors_for_mode(mux_theme.read_theme_mode()),
                    'all': True,
                    'configured': True,
                },
                no_response=True,
                timeout=0.15,
            )

    # Keep persistent floating panel font size matched to the main Kitty OS window.
    need_full_resize = sync_panel_font_size(rc_sock, get_kitty_font_size(boss, os_wid=os_wid))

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
    if need_full_resize or _LAST_PANEL_GEOMETRY.get(rc_sock) != geom_key:
        r1 = send_panel_rc(
            rc_sock,
            'resize-os-window',
            {'action': 'os-panel', 'incremental': not need_full_resize, 'os_panel': os_panel_opts},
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
    cur_fs = get_kitty_font_size(boss, os_wid=_os_wid)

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
        font_size=cur_fs,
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
        if cur_fs:
            _LAST_PANEL_FONT_SIZE[rc_sock] = cur_fs
        with suppress(Exception):
            from . import theme as mux_theme
            mux_theme.sync_panel_rc_when_ready(rc_sock, config_dir=config_dir)
        return True
    except Exception:
        return False


def hide_panel_if_visible(boss: Any, kind: str = 'sp', kitty_pid: int | None = None) -> bool:
    """Hide a visible persistent floating panel without restoring main-window focus.

    Useful right before showing another exclusive-focus overlay panel (e.g. an auth panel)
    so the two overlays never fight for focus and the hidden panel's focus watcher does not
    yank focus back to the main Kitty window.
    """
    kpid = int(kitty_pid or os.getpid())
    p = paths.panel_paths(kind, kpid)
    visible_flag = p['visible']
    rc_sock = p['rc_sock']
    if not os.path.exists(visible_flag):
        return False
    watcher_attr = '_hotkeys_focus_timer_id' if kind == 'hotkeys' else '_sp_focus_timer_id'
    if boss is not None:
        stop_focus_watcher(boss, watcher_attr)
    if os.path.exists(rc_sock):
        send_panel_rc(rc_sock, 'resize-os-window', {'action': 'hide'}, no_response=False)
    cleanup_panel_files([visible_flag])
    return True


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

        cur_fs = get_kitty_font_size(boss, os_wid=os_wid, window=window)
        cmd = _build_panel_base_cmd(
            panel_group=panel_group,
            placement=placement,
            panel_lines=panel_lines,
            panel_cols=panel_cols,
            rc_sock=rc_sock,
            popup_conf=popup_conf,
            use_persistent=use_persistent,
            font_size=cur_fs,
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
            if use_persistent and cur_fs:
                _LAST_PANEL_FONT_SIZE[rc_sock] = cur_fs
            with suppress(Exception):
                from . import theme as mux_theme
                mux_theme.sync_panel_rc_when_ready(rc_sock, config_dir=config_dir)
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


_HOTKEYS_INTERACTIVE_SHELLS = frozenset((
    'sh', 'bash', 'dash', 'zsh', 'fish', 'ksh', 'csh', 'tcsh', 'login', 'zmx',
))


def _resolve_target_os_window_id(boss: Any, window: Any = None) -> int | None:
    os_wid: int | None = None
    with suppress(Exception):
        from kitty.fast_data_types import current_focused_os_window_id
        os_wid = current_focused_os_window_id() or None
    if not os_wid and window is not None and boss is not None:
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
    if not os_wid and boss is not None:
        tm = getattr(boss, 'active_tab_manager', None)
        os_wid = getattr(tm, 'os_window_id', None) if tm is not None else None
    return os_wid


def compute_adaptive_hotkeys_size(
    boss: Any,
    window: Any = None,
    *,
    max_cols: int = HOTKEYS_PANEL_COLUMNS,
    max_lines: int = HOTKEYS_PANEL_LINES,
) -> tuple[int, int]:
    """Compute adaptive ``(columns, lines)`` for the hotkeys panel clamped to the focused OS window."""
    os_wid = _resolve_target_os_window_id(boss, window=window)
    if os_wid is None:
        return (max_cols, max_lines)
    try:
        from kitty.fast_data_types import get_os_window_size
        sz = get_os_window_size(os_wid) or {}
        w_raw = float(sz.get('width') or 0)
        h_raw = float(sz.get('height') or 0)
        cw = float(sz.get('cell_width') or 0)
        ch = float(sz.get('cell_height') or 0)
        if sys.platform == 'darwin':
            w_raw *= float(sz.get('xscale') or 1.0)
            h_raw *= float(sz.get('yscale') or 1.0)
        if w_raw > 0 and cw > 0 and h_raw > 0 and ch > 0:
            parent_cols = int(w_raw // cw)
            parent_rows = int(h_raw // ch)
            target_rows = min(parent_rows - 4, int(round(parent_rows * 0.86)))
            cols = min(max_cols, max(54, parent_cols - 4))
            lines = min(max_lines, max(20, target_rows))
            return (cols, lines)
    except Exception:
        pass
    return (max_cols, max_lines)


def detect_hotkeys_pane_context(window: Any) -> dict[str, Any]:
    """Synchronously collect active-pane foreground command/app/title hints for auto-tab selection."""
    if window is None or getattr(window, 'destroyed', False):
        return {}
    commands: list[str] = []
    shell_idle = False
    app = ''
    title = ''

    def _add_cmd(val: str) -> None:
        s = (val or '').strip()
        if s and s not in commands:
            commands.append(s)

    with suppress(Exception):
        title = str(getattr(window, 'title', '') or '').strip()

    with suppress(Exception):
        from . import tab_model
        rec = tab_model.extract_program_status_record(window)
        if rec:
            app = str(rec.get('app') or '').strip()

    with suppress(Exception):
        from . import telemetry
        ctx = telemetry.detect_remote_context(window)
        host = (ctx.get('host') or '').strip()
        sess = (ctx.get('session') or '').strip()
        if sess:
            metrics = telemetry.get_host_telemetry(host)
            if isinstance(metrics, dict):
                scmds = metrics.get('session_cmds')
                if isinstance(scmds, dict) and sess in scmds:
                    rcmd = scmds[sess]
                    if isinstance(rcmd, (tuple, list)) and len(rcmd) >= 2:
                        c0, c1 = str(rcmd[0] or '').strip(), str(rcmd[1] or '').strip()
                        if not c0 and not c1:
                            shell_idle = True
                        else:
                            _add_cmd(c0)
                            _add_cmd(c1)
                schains = metrics.get('session_cmd_chains')
                if not shell_idle and isinstance(schains, dict) and sess in schains:
                    for item in schains.get(sess) or ():
                        if isinstance(item, (tuple, list)) and len(item) >= 2:
                            _add_cmd(str(item[0] or ''))
                            _add_cmd(str(item[1] or ''))
        elif not host or telemetry.is_local_host(host):
            child = getattr(window, 'child', None)
            fg_procs = getattr(child, 'foreground_processes', None) or ()
            saw_proc = False
            saw_non_shell = False
            for proc in fg_procs:
                cmdline = proc.get('cmdline') if isinstance(proc, dict) else getattr(proc, 'cmdline', None)
                if not cmdline:
                    continue
                saw_proc = True
                toks = [str(t) for t in cmdline if str(t)]
                if not toks:
                    continue
                base = os.path.basename(toks[0].lstrip('-'))
                if base.lower() not in _HOTKEYS_INTERACTIVE_SHELLS:
                    saw_non_shell = True
                    _add_cmd(base)
                    _add_cmd(' '.join(toks))
            if saw_proc and not saw_non_shell:
                shell_idle = True

    active_host = ''
    active_workspaces: list[str] = []
    os_window_contexts: list[list[Any]] = []
    seen_ctxs: set[tuple[str, tuple[str, ...]]] = set()

    def _collect_win_host_ws(w: Any) -> tuple[str, list[str]]:
        w_host = ''
        ws_vals: list[str] = []
        with suppress(Exception):
            from . import state as mux_state
            ws_meta = mux_state.get_workspace_for_window(w)
            if isinstance(ws_meta, dict):
                w_host = str(ws_meta.get('host') or '').strip()
                for k_ws in ('ws_name', 'ws_id'):
                    val_ws = str(ws_meta.get(k_ws) or '').strip().lower()
                    if val_ws and val_ws not in ws_vals:
                        ws_vals.append(val_ws)
        uv_w = getattr(w, 'user_vars', None)
        if isinstance(uv_w, dict):
            if not w_host:
                w_host = str(uv_w.get('shpool_host') or '').strip()
            for k_ws in ('shpool_ws_name', 'shpool_ws_id'):
                val_ws = str(uv_w.get(k_ws) or '').strip().lower()
                if val_ws and val_ws not in ws_vals:
                    ws_vals.append(val_ws)
        if not w_host:
            with suppress(Exception):
                from . import telemetry
                c_w = telemetry.detect_remote_context(w)
                w_host = str((c_w or {}).get('host') or '').strip()
        return (w_host or 'local', ws_vals)

    def _add_ow_ctx(h_val: str, ws_list: list[str]) -> None:
        eff_h = (h_val or '').strip() or 'local'
        clean_ws = sorted({str(x).strip().lower() for x in (ws_list or ()) if str(x).strip()})
        sig = (eff_h.lower(), tuple(clean_ws))
        if sig in seen_ctxs:
            return
        seen_ctxs.add(sig)
        os_window_contexts.append([eff_h, clean_ws])

    with suppress(Exception):
        active_host, active_workspaces = _collect_win_host_ws(window)
        _add_ow_ctx(active_host, active_workspaces)
        tabref = getattr(window, 'tabref', None)
        cur_tab = tabref() if callable(tabref) else None
        tmref = getattr(cur_tab, 'tab_manager_ref', None) if cur_tab is not None else None
        cur_tm = tmref() if callable(tmref) else None
        if cur_tm is not None:
            for cand_tab in getattr(cur_tm, 'tabs', ()):
                live_ws = [w for w in getattr(cand_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
                if not live_ws:
                    continue
                ref_w = getattr(cand_tab, 'active_window', None)
                if ref_w is None or getattr(ref_w, 'destroyed', False):
                    ref_w = live_ws[0]
                ch, cws = _collect_win_host_ws(ref_w)
                _add_ow_ctx(ch, cws)

    return {
        'commands': commands,
        'app': app,
        'title': title,
        'shell_idle': shell_idle,
        'host': active_host,
        'workspaces': active_workspaces,
        'os_window_contexts': os_window_contexts,
    }


def open_hotkeys_panel(boss: Any, window: Any = None, config_dir: str = '') -> None:
    """Open or toggle the persistent hotkeys cheatsheet floating panel."""
    paths.ensure_state_dir()
    kpid = os.getpid()
    panel_group = f'kitty-hotkeys-panel-{kpid}'
    hk_paths = paths.panel_paths('hotkeys', kpid)
    pid_file = hk_paths['pid']
    rc_sock = hk_paths['rc_sock']
    visible_flag = hk_paths['visible']
    context_file = hk_paths['context']
    popup_conf = resolve_popup_conf(config_dir)
    hotkeys_script = os.path.join(_PKG_DIR, 'hotkeys_panel.py')
    python_bin = find_python()
    use_persistent = sys.platform == 'darwin'
    win = window or getattr(boss, 'active_window', None)

    panel_pid = _read_verified_panel_pid(pid_file, rc_sock, use_persistent=use_persistent)
    if panel_pid is not None and is_panel_stale(pid_file, files=_HOTKEYS_PANEL_FILES):
        _close_verified_panel(panel_pid, pid_file, rc_sock, use_persistent=use_persistent)
        panel_pid = None

    panel_cols, panel_lines = compute_adaptive_hotkeys_size(boss, window=win)
    os_wid, placement = compute_centered_panel_placement(boss, panel_cols, panel_lines, window=win)
    os_wid_str = str(os_wid or '')

    def _write_context() -> None:
        with suppress(Exception):
            json_store.atomic_write_json(context_file, detect_hotkeys_pane_context(win))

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
            panel_lines=panel_lines,
            panel_cols=panel_cols,
            os_wid=os_wid,
            watcher_attr='_hotkeys_focus_timer_id',
            handle_opened_token=False,
            on_before_show=_write_context,
        ):
            return
        _close_verified_panel(panel_pid, pid_file, rc_sock, use_persistent=True)

    cleanup_panel_files([rc_sock])
    _write_context()
    with suppress(OSError):
        with open(visible_flag, 'w', encoding='utf-8') as f:
            f.write(os_wid_str)
    start_focus_watcher(boss, '_hotkeys_focus_timer_id', visible_flag, os_wid, handle_opened_token=False)

    cur_fs = get_kitty_font_size(boss, os_wid=os_wid, window=win)
    cmd = _build_panel_base_cmd(
        panel_group=panel_group,
        placement=placement,
        panel_lines=panel_lines,
        panel_cols=panel_cols,
        rc_sock=rc_sock,
        popup_conf=popup_conf,
        use_persistent=use_persistent,
        font_size=cur_fs,
    )
    cmd.extend([
        python_bin,
        hotkeys_script,
        os.path.join(config_dir, 'kitty.conf'),
        pid_file,
        rc_sock if use_persistent else '',
        visible_flag,
        str(kpid),
        context_file,
    ])
    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        if use_persistent:
            if cur_fs:
                _LAST_PANEL_FONT_SIZE[rc_sock] = cur_fs
            with suppress(Exception):
                from . import theme as mux_theme
                mux_theme.sync_panel_rc_when_ready(rc_sock, config_dir=config_dir)
        return
    except Exception as err:
        with suppress(Exception):
            from kitty.utils import log_error
            log_error(f'kitty_mux hotkeys popup failed: {err}')
    boss.launch(
        '--type=overlay',
        '--title=Kitty Hotkeys',
        python_bin,
        hotkeys_script,
        os.path.join(config_dir, 'kitty.conf'),
        '',
        '',
        '',
        str(kpid),
        context_file,
    )
