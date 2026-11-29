"""Session autosave & restored-prompt command prefill engine for kitty-mux."""

from __future__ import annotations

from contextlib import suppress
import json
import os
import shlex
import tempfile
import termios
import time
from typing import Any

from kitty.boss import Boss
try:
    from kitty.child import _ppid_of_process
except ImportError:
    def _ppid_of_process(pid: int) -> int:
        try:
            with open(f'/proc/{pid}/stat', encoding='utf-8') as f:
                stat_txt = f.read()
            rparen = stat_txt.rfind(')')
            if rparen >= 0:
                fields = stat_txt[rparen + 2:].split()
                if len(fields) > 1:
                    return int(fields[1])
        except Exception:
            pass
        return 0

from kitty.fast_data_types import add_timer, get_options, remove_timer
try:
    from kitty.logout_session import is_logout_in_progress
except ImportError:
    def is_logout_in_progress() -> bool:
        return False
from kitty.notifications import OnlyWhen
from kitty.utils import log_error, resolved_shell
from kitty.window import Window

from . import config as mux_config
from . import state as ws_state

SESSION_FILE = os.path.join(mux_config.get_config_dir(), 'last.kitty-session')
STATE_DIR = os.path.expanduser('~/.local/state/kitty')
SESSION_PREFILL_FILE = os.path.join(STATE_DIR, 'session-prefill.json')
LOGOUT_PREFILL_FILE = os.path.join(STATE_DIR, 'logout-prefill.json')

POLL_INTERVAL_SECONDS = 0.05
STARTUP_SETTLE_SECONDS = 0.05
MAX_POLL_ATTEMPTS = 120
LOGOUT_CLEANUP_SECONDS = 15.0
AUTOSAVE_STARTUP_GRACE_SECONDS = 10.0
AUTOSAVE_DEBOUNCE_SECONDS = 3.0
AUTOSAVE_INTERVAL_SECONDS = 60.0

_RESTORE_MODE: str | None = None
_SCHEDULED_WINDOWS: set[int] = set()
_LOADED_AT: float = time.monotonic()
_AUTOSAVE_PERIODIC_STARTED: bool = False
_AUTOSAVE_DEBOUNCE_TIMER_ID: int | None = None
_LAST_SAVED_SNAPSHOT: tuple[str, tuple[tuple[str, str], ...]] | None = None


def _resume_commands_map() -> dict[str, str]:
    cfg = mux_config.load_config()
    raw = ((cfg.get('session_prefill') or {}).get('resume_commands') or {})
    return {str(k): str(v) for k, v in raw.items() if k and v}


def _quote_arg(arg: str) -> str:
    """Quote a command argument as a single line without raw newlines."""
    if '\n' not in arg and '\r' not in arg:
        return shlex.quote(arg)
    escaped = (
        arg.replace('\\', '\\\\')
        .replace("'", "\\'")
        .replace('\n', '\\n')
        .replace('\r', '\\r')
    )
    return f"$'{escaped}'"


def _normalize_prefill_cmdline(cmdline: list[str]) -> list[str]:
    """Apply configured bare-command resume mappings (e.g. `agy` -> `agy -c`)."""
    if not cmdline:
        return cmdline
    resume_map = _resume_commands_map()
    base = os.path.basename(cmdline[0])
    target = resume_map.get(base)
    if not target:
        return cmdline
    target_parts = shlex.split(target)
    if not target_parts:
        return cmdline
    rest = cmdline[1:]
    if not rest:
        return target_parts
    extra_flags = target_parts[1:]
    if not extra_flags:
        return cmdline
    if any(arg in ('-c', '--continue', '-h', '--help', '-v', '--version', *extra_flags) for arg in rest):
        return cmdline
    if rest[0].startswith('-'):
        return [*target_parts, *rest]
    return cmdline


def _normalize_prefill_str(cmd: str | None) -> str | None:
    if not isinstance(cmd, str) or not cmd:
        return None
    stripped = cmd.strip()
    if not stripped:
        return None
    resume_map = _resume_commands_map()
    base = os.path.basename(stripped)
    if ' ' not in stripped and base in resume_map:
        return resume_map[base]
    return cmd


def _foreground_command_for_window(window: Window) -> str | None:
    """Return the foreground command running inside a window's shell, if any."""
    if getattr(window, 'destroyed', False):
        return None
    spec = getattr(window, 'creation_spec', None)
    if spec and getattr(spec, 'cmd', None):
        if spec.cmd != resolved_shell(get_options()):
            return None
    child = getattr(window, 'child', None)
    if child is None or child.child_fd is None:
        return None
    root_pid = getattr(child, 'root_pid', None) or getattr(child, 'pid', None)
    if not root_pid:
        return None
    candidates = [
        proc for proc in child.foreground_processes
        if proc.get('pid') and proc['pid'] != root_pid and proc.get('cmdline')
    ]
    if not candidates:
        return None

    def sort_key(proc: dict[str, Any]) -> tuple[int, int]:
        pid = proc['pid']
        try:
            is_direct = 0 if _ppid_of_process(pid) == root_pid else 1
        except Exception:
            is_direct = 1
        return (is_direct, pid)

    chosen = min(candidates, key=sort_key)
    cmdline = chosen.get('cmdline') or []
    if not cmdline:
        return None
    cmdline = _normalize_prefill_cmdline(list(cmdline))
    return ' '.join(_quote_arg(part) for part in cmdline)


def _collect_commands(boss: Boss) -> dict[str, str]:
    """Collect running foreground commands keyed by window ID."""
    commands: dict[str, str] = {}
    for window in boss.all_windows:
        try:
            cmd = _foreground_command_for_window(window)
        except Exception as err:
            log_error(f'kitty_mux session_prefill: failed inspecting window {window.id}: {err}')
            cmd = None
        if cmd:
            commands[str(window.id)] = cmd
    return commands


def _atomic_write_json(path: str, payload: dict[str, Any]) -> None:
    """Atomically write JSON with 0600 permissions."""
    parent = os.path.dirname(path)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    tmp_path = ''
    try:
        with tempfile.NamedTemporaryFile(
            mode='w',
            dir=parent,
            prefix='.tmp-',
            suffix='.json',
            delete=False,
            encoding='utf-8',
        ) as handle:
            tmp_path = handle.name
            os.chmod(tmp_path, 0o600)
            json.dump(payload, handle)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path:
            with suppress(OSError):
                os.unlink(tmp_path)
        raise


def _read_json(path: str) -> dict[str, Any] | None:
    try:
        with open(path, encoding='utf-8') as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else None
    except FileNotFoundError:
        return None
    except Exception as err:
        log_error(f'kitty_mux session_prefill: failed reading {path}: {err}')
        return None


def _launched_with_explicit_session_or_cmd(boss: Boss) -> bool:
    """Return True if kitty was started for a one-off command or --session override."""
    args = getattr(boss, 'args', None)
    if args is None:
        return False
    if getattr(args, 'args', None):
        return True
    session_arg = getattr(args, 'session', None)
    if session_arg and os.path.abspath(os.path.expanduser(session_arg)) != os.path.abspath(SESSION_FILE):
        return True
    return False


def _build_save_session_args() -> list[str]:
    save_args = ['--save-only']
    with suppress(Exception):
        from kitty.session import save_as_session_options
        if '--os-window-geometry' in save_as_session_options():
            save_args.append('--os-window-geometry')
    return save_args


def _serialize_session_text(boss: Boss, save_args: list[str]) -> str | None:
    try:
        from kitty.session import parse_save_as_options_spec_args

        ws_os_wids: set[int] = set()
        with suppress(Exception):
            ws_state.save_open_workspaces_snapshot(boss)
            ws_os_wids = set(ws_state.all_os_window_workspaces().keys())

        opts, _ = parse_save_as_options_spec_args(list(save_args))
        if not ws_os_wids:
            return '\n'.join(boss.serialize_state_as_session(SESSION_FILE, opts))

        local_tms = [
            tm for tm in boss.all_tab_managers
            if getattr(tm, 'os_window_id', None) not in ws_os_wids
        ]
        if not local_tms:
            return ''
        chunks: list[str] = []
        for idx, tm in enumerate(local_tms):
            if idx > 0:
                chunks.append('')
                chunks.append('new_os_window')
            chunks.extend(tm.serialize_state_as_session(SESSION_FILE, opts))
        return '\n'.join(chunks)
    except Exception:
        return None


def _atomic_write_text(path: str, content: str) -> None:
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    tmp_path = ''
    try:
        with tempfile.NamedTemporaryFile(
            mode='w',
            dir=parent,
            prefix='.tmp-',
            suffix='.kitty-session',
            delete=False,
            encoding='utf-8',
        ) as handle:
            tmp_path = handle.name
            handle.write(content)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path:
            with suppress(OSError):
                os.unlink(tmp_path)
        raise


def save_regular_session(boss: Boss, force: bool = True) -> int:
    """Save current layout and foreground commands for startup_session restore."""
    global _LAST_SAVED_SNAPSHOT
    commands = _collect_commands(boss)
    save_args = _build_save_session_args()
    session_text = _serialize_session_text(boss, save_args)

    if session_text is not None:
        if not session_text.strip():
            return len(commands)
        snapshot = (session_text, tuple(sorted(commands.items())))
        if (
            not force
            and _LAST_SAVED_SNAPSHOT == snapshot
            and os.path.exists(SESSION_FILE)
            and os.path.exists(SESSION_PREFILL_FILE)
        ):
            return len(commands)
        _atomic_write_json(SESSION_PREFILL_FILE, {'windows': commands})
        with suppress(FileNotFoundError):
            os.unlink(LOGOUT_PREFILL_FILE)
        _atomic_write_text(SESSION_FILE, session_text)
        _LAST_SAVED_SNAPSHOT = snapshot
        return len(commands)

    _atomic_write_json(SESSION_PREFILL_FILE, {'windows': commands})
    with suppress(FileNotFoundError):
        os.unlink(LOGOUT_PREFILL_FILE)
    boss.save_as_session(*save_args, SESSION_FILE)
    return len(commands)


def _can_autosave(boss: Boss) -> bool:
    if (time.monotonic() - _LOADED_AT) < AUTOSAVE_STARTUP_GRACE_SECONDS:
        return False
    if is_logout_in_progress():
        return False
    if _launched_with_explicit_session_or_cmd(boss):
        return False
    if not any(boss.all_windows):
        return False
    return True


def _run_autosave(boss: Boss) -> None:
    if not _can_autosave(boss):
        return
    try:
        save_regular_session(boss, force=False)
    except Exception as err:
        log_error(f'kitty_mux session_prefill: autosave failed: {err}')


def _cancel_autosave_debounce() -> None:
    global _AUTOSAVE_DEBOUNCE_TIMER_ID
    if _AUTOSAVE_DEBOUNCE_TIMER_ID is not None:
        with suppress(Exception):
            remove_timer(_AUTOSAVE_DEBOUNCE_TIMER_ID)
        _AUTOSAVE_DEBOUNCE_TIMER_ID = None


def _schedule_autosave(boss: Boss) -> None:
    global _AUTOSAVE_DEBOUNCE_TIMER_ID
    if is_logout_in_progress() or _launched_with_explicit_session_or_cmd(boss):
        return
    _cancel_autosave_debounce()

    def _fire(_timer_id: int | None) -> None:
        global _AUTOSAVE_DEBOUNCE_TIMER_ID
        _AUTOSAVE_DEBOUNCE_TIMER_ID = None
        _run_autosave(boss)

    _AUTOSAVE_DEBOUNCE_TIMER_ID = add_timer(_fire, AUTOSAVE_DEBOUNCE_SECONDS, False)


def _cleanup_logout_prefill(_timer_id: int | None = None) -> None:
    with suppress(FileNotFoundError):
        os.unlink(LOGOUT_PREFILL_FILE)


def _ensure_restore_mode() -> str:
    global _RESTORE_MODE
    if _RESTORE_MODE is None:
        if os.path.exists(LOGOUT_PREFILL_FILE):
            _RESTORE_MODE = 'logout'
            add_timer(_cleanup_logout_prefill, LOGOUT_CLEANUP_SECONDS, False)
        else:
            _RESTORE_MODE = 'session'
    return _RESTORE_MODE


def _take_command_for_serialized_id(boss: Boss, serialized_id: int) -> str | None:
    key = str(serialized_id)
    mode = _ensure_restore_mode()
    if mode == 'logout':
        data = _read_json(LOGOUT_PREFILL_FILE)
        if not data:
            return None
        windows = data.get('windows')
        if not isinstance(windows, dict):
            return None
        cmd = windows.pop(key, None)
        if windows:
            _atomic_write_json(LOGOUT_PREFILL_FILE, {'windows': windows})
        else:
            _cleanup_logout_prefill()
        return _normalize_prefill_str(cmd)

    if _launched_with_explicit_session_or_cmd(boss):
        return None
    data = _read_json(SESSION_PREFILL_FILE)
    if not data:
        return None
    windows = data.get('windows')
    if not isinstance(windows, dict):
        return None
    cmd = windows.get(key)
    return _normalize_prefill_str(cmd)


def _is_shell_at_prompt(window: Window) -> bool:
    if getattr(window, 'destroyed', False) or getattr(window, 'child_died', False):
        return False
    child = getattr(window, 'child', None)
    if child is None or child.child_fd is None:
        return False
    root_pid = child.root_pid
    if not root_pid:
        return False
    if getattr(child, 'kitty_wrappers', None) and not getattr(child, 'resolved_root_pid', None):
        return False
    fg = child.foreground_processes
    if len(fg) != 1 or fg[0].get('pid') != root_pid:
        return False
    screen = getattr(window, 'screen', None)
    if screen is None or getattr(screen, 'in_alternate_screen', False):
        return False
    try:
        lflag = termios.tcgetattr(child.child_fd)[3]
    except (termios.error, OSError):
        return False
    return not (lflag & termios.ICANON) and not (lflag & termios.ECHO)


def _schedule_prefill_poll(boss: Boss, window_id: int, cmd: str) -> None:
    st = {'attempts': 0, 'ready_ticks': 0}

    def poll(timer_id: int | None) -> None:
        st['attempts'] += 1
        window = boss.window_id_map.get(window_id)
        if (
            window is None
            or getattr(window, 'destroyed', False)
            or getattr(window, 'child_died', False)
            or st['attempts'] > MAX_POLL_ATTEMPTS
        ):
            if timer_id is not None:
                remove_timer(timer_id)
            return

        if _is_shell_at_prompt(window):
            st['ready_ticks'] += 1
            if st['ready_ticks'] >= 2:
                if '\n' not in cmd and '\r' not in cmd:
                    window.write_to_child(cmd)
                if timer_id is not None:
                    remove_timer(timer_id)
        else:
            st['ready_ticks'] = 0

    add_timer(poll, POLL_INTERVAL_SECONDS, True)


def _begin_prefill_for_window(boss: Boss, window_id: int) -> None:
    window = boss.window_id_map.get(window_id)
    if window is None or getattr(window, 'destroyed', False):
        return
    serialized_id = getattr(window, 'serialized_id', 0)
    if not serialized_id:
        return
    cmd = _take_command_for_serialized_id(boss, serialized_id)
    if cmd:
        _schedule_prefill_poll(boss, window_id, cmd)


def on_load(boss: Boss, data: dict[str, Any]) -> None:
    global _LOADED_AT, _AUTOSAVE_PERIODIC_STARTED
    _LOADED_AT = time.monotonic()
    _ensure_restore_mode()
    if not _AUTOSAVE_PERIODIC_STARTED:
        _AUTOSAVE_PERIODIC_STARTED = True
        add_timer(lambda _tid: _run_autosave(boss), AUTOSAVE_INTERVAL_SECONDS, True)


def on_resize(boss: Boss, window: Window, data: dict[str, Any]) -> None:
    _schedule_autosave(boss)
    old_geom = data.get('old_geometry')
    if old_geom is None or old_geom.xnum != 0 or old_geom.ynum != 0:
        return
    if window.id in _SCHEDULED_WINDOWS:
        return
    _SCHEDULED_WINDOWS.add(window.id)
    add_timer(
        lambda _tid, wid=window.id: _begin_prefill_for_window(boss, wid),
        STARTUP_SETTLE_SECONDS,
        False,
    )


def on_close(boss: Boss, window: Window, data: dict[str, Any]) -> None:
    _SCHEDULED_WINDOWS.discard(window.id)
    _schedule_autosave(boss)


def on_title_change(boss: Boss, window: Window, data: dict[str, Any]) -> None:
    _schedule_autosave(boss)


def on_cmd_startstop(boss: Boss, window: Window, data: dict[str, Any]) -> None:
    _schedule_autosave(boss)


def on_set_user_var(boss: Boss, window: Window, data: dict[str, Any]) -> None:
    if data.get('key') in ('shpool_host', 'shpool_session', 'remote_cwd', 'tab_name'):
        _schedule_autosave(boss)


def on_quit(boss: Boss, window: Window, data: dict[str, Any]) -> None:
    if not data.get('confirmed'):
        return
    _cancel_autosave_debounce()
    if not any(boss.all_windows):
        return
    if is_logout_in_progress():
        _atomic_write_json(LOGOUT_PREFILL_FILE, {'windows': _collect_commands(boss)})
        return
    if _launched_with_explicit_session_or_cmd(boss):
        return
    save_regular_session(boss, force=True)


def save_session_action(boss: Boss, target_window_id: int) -> None:
    if not any(boss.all_windows):
        return
    count = save_regular_session(boss, force=True)
    target = boss.window_id_map.get(target_window_id) or boss.active_window
    if target is not None:
        with suppress(Exception):
            nc = boss.notification_manager.create_notification_cmd()
            nc.title = 'Kitty session saved'
            nc.body = f'Saved layout with {count} command prompt prefill(s).'
            nc.only_when = OnlyWhen.always
            boss.notification_manager.notify_with_command(nc, target.id)
