"""Shared helpers for kitty-mux kitten action modules (S-1)."""

from __future__ import annotations

from contextlib import suppress
import os
from typing import Any
import uuid

from . import ctl_server
from . import manifest
from . import panel_proto
from . import registry
from . import ssh_util
from . import state as shpool_state
from . import zmx

_PKG_DIR = os.path.dirname(os.path.realpath(__file__))
PYTHON_BIN = panel_proto.find_python()
SHPOOL_SSH_SCRIPT = os.path.join(_PKG_DIR, 'ssh.py')
COPY_MODE_SCRIPT = os.path.join(_PKG_DIR, 'copy_mode.py')
LINK_PICKER_SCRIPT = os.path.join(_PKG_DIR, 'link_picker.py')


def notify(boss: Any, target_window_id: int, title: str, body: str) -> None:
    target = boss.window_id_map.get(target_window_id) or boss.active_window
    if target is None:
        return
    with suppress(Exception):
        from kitty.notifications import OnlyWhen
        nc = boss.notification_manager.create_notification_cmd()
        nc.title = title
        nc.body = body
        nc.only_when = OnlyWhen.always
        nc.identifier = f'kmux-internal:{uuid.uuid4().hex[:8]}'
        boss.notification_manager.notify_with_command(nc, target.id)


def focus_os_window_safe(os_wid: int | None) -> None:
    if os_wid is None:
        return
    with suppress(Exception):
        from kitty.fast_data_types import focus_os_window
        focus_os_window(os_wid)


def resolve_target_os_wid(boss: Any, window: Any, raw_target: str | None) -> int | None:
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


def collect_open_sessions_for_host(boss: Any, host: str) -> set[str]:
    sessions: set[str] = set()
    for w in boss.all_windows:
        ctx = shpool_state.detect_remote_context(w)
        if ctx['host'] == host and ctx['session']:
            sessions.add(ctx['session'])
    return sessions


def launch_remote_shpool(
    boss: Any,
    host: str,
    session: str,
    cwd: str | None,
    launch_type: str,
    location: str | None = None,
    ws_id: str | None = None,
    ws_name: str | None = None,
    client_id: str | None = None,
    *,
    pin_icon: str = '',
    title: str = '',
    exec_cmd: str = '',
    extra_opts: list[str] | None = None,
) -> Any:
    valid_host = ssh_util.LOCAL_HOST_ALIAS if ssh_util.is_local_host(host) else ssh_util.validate_host(host)
    valid_sess = zmx.validate_session_name(session)
    with suppress(Exception):
        ctl_server.ensure_host_server(boss, valid_host)

    sname = shpool_state.make_kitty_session_name(valid_host, ws_id) if ws_id else None
    launch_args = manifest.build_managed_pane_launch_args(
        valid_host,
        valid_sess,
        cwd=cwd or '',
        ws_id=ws_id or '',
        ws_name=ws_name or '',
        client_id=client_id or '',
        pin_icon=pin_icon,
        title=title,
        exec_cmd=exec_cmd,
        launch_type=launch_type,
        location=location,
        add_to_session=sname,
        extra_opts=extra_opts,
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
                exec_cmd=exec_cmd,
                pane_title=title,
            )
        if pin_icon:
            uv_new = getattr(new_win, 'user_vars', None)
            if isinstance(uv_new, dict):
                uv_new['pin_icon'] = pin_icon
        if sname and (getattr(new_win, 'created_in_session_name', None) or '') != sname:
            with suppress(Exception):
                new_win.created_in_session_name = sname
    return new_win
