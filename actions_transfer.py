"""Tab/workspace/pane transfer kitten actions (S-1 / F-3)."""

from __future__ import annotations

from contextlib import nullcontext, suppress
import types
from typing import Any

from . import actions_common as common
from . import ctl_server
from . import mainthread
from . import mux as shpool_mux
from . import panel_proto
from . import registry
from . import state as shpool_state
from . import telemetry
from . import ws_sync


def _os_win_ws_set(ow: int | None) -> set[str]:
    if ow is None:
        return set()
    return {m['session_name'] for m in shpool_state.get_workspaces_in_os_window(ow) if m.get('session_name')}


def _adopt_local_session_name(tm_obj: Any, ws_set: set[str]) -> str:
    if tm_obj is None:
        return ''
    for cand_t in getattr(tm_obj, 'tabs', ()):
        t_sn = shpool_state.tab_session_name(cand_t)
        if registry.canonical_session_key(t_sn, ws_set) == registry.LOCAL_SESSION_KEY:
            return t_sn
    return ''


def _project_dst_payload(
    cur_dst_tm: Any,
    cur_dst_ws: dict[str, Any],
    cur_src_tab: Any,
    cur_src_ws: dict[str, Any],
) -> dict[str, Any] | None:
    """Build projected destination manifest BEFORE mutating Kitty/registry (F-3)."""
    base_dst = shpool_mux.serialize_tab_manager_to_workspace(cur_dst_tm, cur_dst_ws, shpool_state)
    one_tab_tm = types.SimpleNamespace(tabs=[cur_src_tab], active_tab=cur_src_tab)
    src_only = shpool_mux.serialize_tab_manager_to_workspace(one_tab_tm, cur_src_ws, shpool_state)
    if base_dst is None or src_only is None or not src_only.get('tabs'):
        return base_dst
    out = dict(base_dst)
    out['tabs'] = list(base_dst.get('tabs') or []) + list(src_only['tabs'])
    out['active_tab_idx'] = len(out['tabs']) - 1
    return out


def _apply_local_tab_move(
    boss: Any,
    *,
    src_ow: int,
    dst_ow: int,
    src_tab_id: int | None,
    cur_src_key: str,
    dst_key: str,
    is_final_tab: bool,
    cur_src_ws: dict[str, Any] | None,
    cur_dst_ws: dict[str, Any] | None,
) -> bool:
    """Apply the Kitty tab move + registry pane rekey on the main thread."""
    cur_src_tm = boss.os_window_map.get(src_ow)
    cur_dst_tm = boss.os_window_map.get(dst_ow)
    if cur_src_tm is None or cur_dst_tm is None:
        return False
    cur_src_tab = next((t for t in getattr(cur_src_tm, 'tabs', ()) if getattr(t, 'id', None) == src_tab_id), None)
    if cur_src_tab is None:
        return False
    live_wins = [w for w in getattr(cur_src_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
    if not live_wins:
        return False

    cur_dst_ws_set = _os_win_ws_set(dst_ow)
    active_w = getattr(cur_src_tab, 'active_window', None) or live_wins[0]
    eff_dst_sn = (
        cur_dst_ws['session_name']
        if cur_dst_ws is not None
        else _adopt_local_session_name(cur_dst_tm, cur_dst_ws_set)
    )

    moved_tab = cur_src_tab
    moved_tm = cur_src_tm
    if dst_ow != src_ow:
        new_t = boss._move_tab_to(cur_src_tab, dst_ow)
        if new_t is None:
            return False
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

    if is_final_tab and cur_src_ws is not None:
        ws_sync.clear_workspace(cur_src_ws['host'], cur_src_ws['ws_id'])
        shpool_state.unregister_os_window_workspace(src_ow, cur_src_key)
        ws_sync.save_desired_open_workspaces()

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
    common.focus_os_window_safe(dst_ow)
    with suppress(Exception):
        shpool_state.sync_tab_bar_filter(boss)
    with suppress(Exception):
        cur_src_tm.mark_tab_bar_dirty()
    if moved_tm is not None and moved_tm is not cur_src_tm:
        with suppress(Exception):
            moved_tm.mark_tab_bar_dirty()
    return True


def handle_move_tab_to_session(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    """Move a tab between sessions/OS windows with remote-first atomic transfer_panes (P0-5 / E-4 / F-3)."""
    if len(args) < 3:
        return
    arg2 = args[2].strip()
    src_tm = src_tab = None
    src_ow = dst_ow = None
    dst_key = ''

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
        same_host_sessions: list[str] = []
        for cand_sn in shpool_state.get_ordered_sessions_in_os_window(boss, src_ow):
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
            common.notify(boss, target_window_id, 'Move Tab', f'No other {src_host} session in this window')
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
                        src_tm, src_tab = cand_tm, cand_t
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
        if raw_dst in ('', registry.LOCAL_SESSION_KEY, 'last'):
            dst_key = registry.LOCAL_SESSION_KEY
        elif raw_dst in dst_ws_set:
            dst_key = raw_dst
        else:
            common.notify(boss, target_window_id, 'Move Tab', f'Destination workspace {raw_dst} is not open')
            return
        src_ws = shpool_state.get_os_window_workspace(src_ow, src_key) if src_key != registry.LOCAL_SESSION_KEY else None
        src_host = (src_ws.get('host') if src_ws else 'local') or 'local'

    if dst_ow == src_ow and dst_key == src_key:
        return
    dst_ws = shpool_state.get_os_window_workspace(dst_ow, dst_key) if dst_key != registry.LOCAL_SESSION_KEY else None
    live_check = [w for w in getattr(src_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
    if not live_check:
        return
    if (src_ws is not None and src_ws.get('detached')) or any(registry.is_placeholder_window(w) for w in live_check):
        common.notify(boss, target_window_id, 'Move Tab', 'Cannot move a taken-over/placeholder tab')
        return
    if dst_ws is not None and dst_ws.get('detached'):
        common.notify(boss, target_window_id, 'Move Tab', 'Cannot move tab into a detached/taken-over workspace')
        return
    dst_host = (dst_ws.get('host') if dst_ws else 'local') or 'local'
    if dst_host != src_host:
        common.notify(boss, target_window_id, 'Move Tab', f'Cannot move tab across hosts ({src_host} → {dst_host})')
        return
    # F-3: Apply per-pane host check only when moving into/out of a workspace so standalone
    # remote tabs can still move between two OS windows' __local__ sessions.
    if dst_ws is not None or src_ws is not None:
        pane_hosts = {((registry.resolve_pane_identity(w) or {}).get('host') or 'local') for w in live_check}
        if any(ph != dst_host for ph in pane_hosts):
            common.notify(boss, target_window_id, 'Move Tab', f'Cannot move tab across hosts ({", ".join(sorted(pane_hosts))} → {dst_host})')
            return
    if dst_ws is not None:
        if not any(bool((registry.resolve_pane_identity(w) or {}).get('session')) for w in live_check):
            common.notify(boss, target_window_id, 'Move Tab', 'Cannot move an unmanaged local tab into a workspace')
            return

    src_tab_id = getattr(src_tab, 'id', None)
    src_tabs = [
        t for t in getattr(src_tm, 'tabs', ())
        if registry.canonical_session_key(shpool_state.tab_session_name(t), _os_win_ws_set(src_ow)) == src_key
    ]
    is_final_tab_initial = (len(src_tabs) <= 1) and (src_ws is not None)

    def _execute_move() -> None:
        cur_src_tm = boss.os_window_map.get(src_ow) if src_ow is not None else None
        cur_dst_tm = boss.os_window_map.get(dst_ow) if dst_ow is not None else None
        if cur_src_tm is None or cur_dst_tm is None or src_ow is None or dst_ow is None:
            return
        cur_src_tab = next((t for t in getattr(cur_src_tm, 'tabs', ()) if getattr(t, 'id', None) == src_tab_id), None)
        if cur_src_tab is None:
            return
        live_wins = [w for w in getattr(cur_src_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
        if not live_wins or any(registry.is_placeholder_window(w) for w in live_wins):
            return

        cur_src_ws_set = _os_win_ws_set(src_ow)
        cur_src_key = registry.canonical_session_key(shpool_state.tab_session_name(cur_src_tab), cur_src_ws_set)
        if dst_ow == src_ow and cur_src_key == dst_key:
            return
        cur_src_ws = shpool_state.get_os_window_workspace(src_ow, cur_src_key) if cur_src_key != registry.LOCAL_SESSION_KEY else None
        cur_dst_ws = shpool_state.get_os_window_workspace(dst_ow, dst_key) if dst_key != registry.LOCAL_SESSION_KEY else None
        if (cur_src_ws is not None and cur_src_ws.get('detached')) or (cur_dst_ws is not None and cur_dst_ws.get('detached')):
            common.notify(boss, target_window_id, 'Move Tab', 'Workspace became detached; move cancelled')
            return
        if dst_key != registry.LOCAL_SESSION_KEY and cur_dst_ws is None:
            common.notify(boss, target_window_id, 'Move Tab', 'Destination workspace is no longer open')
            return
        cur_src_host = (cur_src_ws.get('host') if cur_src_ws else 'local') or 'local'
        cur_dst_host = (cur_dst_ws.get('host') if cur_dst_ws else 'local') or 'local'
        if cur_src_host != cur_dst_host:
            common.notify(boss, target_window_id, 'Move Tab', f'Cannot move tab across hosts ({cur_src_host} → {cur_dst_host})')
            return
        if cur_dst_ws is not None or cur_src_ws is not None:
            cur_pane_hosts = {((registry.resolve_pane_identity(w) or {}).get('host') or 'local') for w in live_wins}
            if any(ph != cur_dst_host for ph in cur_pane_hosts):
                common.notify(boss, target_window_id, 'Move Tab', f'Cannot move tab across hosts ({", ".join(sorted(cur_pane_hosts))} → {cur_dst_host})')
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
            s = ((registry.resolve_pane_identity(w) or {}).get('session') or '').strip()
            if s and s not in moved_sessions:
                moved_sessions.append(s)

        # F-3: Remote-first atomic transfer_panes BEFORE mutating Kitty/registry so failures or
        # taken_over NEVER leave ghost 0-tab src registrations or split ownership in dst.json!
        if cur_src_ws is not None and moved_sessions:
            t_host = cur_src_ws['host']
            t_src_id = cur_src_ws['ws_id']
            t_dst_id = cur_dst_ws['ws_id'] if cur_dst_ws is not None else ''
            t_cid = cur_src_ws['client_id']
            projected_dst = (
                _project_dst_payload(cur_dst_tm, cur_dst_ws, cur_src_tab, cur_src_ws)
                if cur_dst_ws is not None
                else None
            )
            shpool_state.set_os_window_detaching(src_ow, True, session_name=cur_src_key)
            if cur_dst_ws is not None:
                shpool_state.set_os_window_detaching(dst_ow, True, session_name=dst_key)

            def _on_transfer_done(res: Any, exc: BaseException | None) -> None:
                try:
                    ok_tr = exc is None and isinstance(res, tuple) and bool(res[0])
                    if not ok_tr:
                        err_msg = str(exc) if exc is not None else (str(res[2]) if isinstance(res, tuple) and len(res) > 2 else 'transfer failed')
                        common.notify(boss, target_window_id, f'Transfer failed ({t_host})', err_msg)
                        return
                    data = res[1] if isinstance(res[1], dict) else {}
                    applied = _apply_local_tab_move(
                        boss,
                        src_ow=src_ow,
                        dst_ow=dst_ow,
                        src_tab_id=src_tab_id,
                        cur_src_key=cur_src_key,
                        dst_key=dst_key,
                        is_final_tab=is_final_tab,
                        cur_src_ws=cur_src_ws,
                        cur_dst_ws=cur_dst_ws,
                    )
                    if not applied:
                        return
                    ws_sync.reset_saved_sig(t_host, t_src_id)
                    if t_dst_id:
                        ws_sync.reset_saved_sig(t_host, t_dst_id)
                    if not is_final_tab:
                        if isinstance(data.get('src_rev'), int):
                            registry.update_workspace_rev(src_ow, data['src_rev'], session_name=cur_src_key)
                        ws_sync.schedule_save(boss, src_ow, session_name=cur_src_key)
                    if isinstance(data.get('dst_rev'), int) and cur_dst_ws is not None:
                        registry.update_workspace_rev(dst_ow, data['dst_rev'], session_name=dst_key)
                finally:
                    if cur_dst_ws is not None:
                        shpool_state.set_os_window_detaching(dst_ow, False, session_name=dst_key)
                    if not is_final_tab or shpool_state.get_os_window_workspace(src_ow, cur_src_key) is not None:
                        shpool_state.set_os_window_detaching(src_ow, False, session_name=cur_src_key)

            mainthread.run_async(
                lambda: shpool_mux.transfer_panes(
                    t_host, t_src_id, t_dst_id, moved_sessions, t_cid, dst_payload=projected_dst
                ),
                _on_transfer_done,
                name=f'kitty-mux-transfer-{t_src_id}',
            )
            return

        # Non-remote-transfer path (e.g. __local__ -> __local__, or empty final workspace tab)
        if cur_src_ws is not None:
            shpool_state.set_os_window_detaching(src_ow, True, session_name=cur_src_key)
        if cur_dst_ws is not None:
            shpool_state.set_os_window_detaching(dst_ow, True, session_name=dst_key)
        try:
            applied = _apply_local_tab_move(
                boss,
                src_ow=src_ow,
                dst_ow=dst_ow,
                src_tab_id=src_tab_id,
                cur_src_key=cur_src_key,
                dst_key=dst_key,
                is_final_tab=is_final_tab,
                cur_src_ws=cur_src_ws,
                cur_dst_ws=cur_dst_ws,
            )
        finally:
            if cur_dst_ws is not None:
                shpool_state.set_os_window_detaching(dst_ow, False, session_name=dst_key)
            if cur_src_ws is not None and shpool_state.get_os_window_workspace(src_ow, cur_src_key) is not None:
                shpool_state.set_os_window_detaching(src_ow, False, session_name=cur_src_key)
        if not applied:
            return
        if is_final_tab and cur_src_ws is not None:
            e_host, e_src_id, e_cid = cur_src_ws['host'], cur_src_ws['ws_id'], cur_src_ws['client_id']
            mainthread.run_async(
                lambda: shpool_mux.delete_workspace_if_owner(e_host, e_src_id, e_cid),
                lambda _r, _e: None,
                name=f'kitty-mux-del-empty-{e_src_id}',
            )
        if cur_dst_ws is not None:
            ws_sync.schedule_save(boss, dst_ow, session_name=dst_key)

    if is_final_tab_initial and src_ws is not None:
        ws_label = src_ws.get('ws_name') or src_ws['ws_id']
        dst_label = (dst_ws.get('ws_name') or dst_ws['ws_id']) if dst_ws else 'local'
        confirm_win = getattr(src_tab, 'active_window', None) or window
        boss.confirm(
            f"Move final tab to '{dst_label}' and DELETE empty workspace '{ws_label}' on {src_host}?",
            lambda confirmed: _execute_move() if confirmed else None,
            window=confirm_win,
            title='Move Final Tab',
        )
        return
    _execute_move()


def handle_move_workspace_os_window(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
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
        common.notify(boss, target_window_id, 'Move Workspace', f'Could not move workspace {sname}')


def _project_pane_into_dst_payload(
    cur_dst_tm: Any,
    cur_dst_ws: dict[str, Any],
    dst_tab_id: int,
    src_win: Any,
    cur_src_ws: dict[str, Any],
) -> dict[str, Any] | None:
    """Project `src_win` joined into `dst_tab_id` inside `cur_dst_ws`'s manifest BEFORE mutating Kitty."""
    base_dst = shpool_mux.serialize_tab_manager_to_workspace(cur_dst_tm, cur_dst_ws, shpool_state)
    if base_dst is None or not base_dst.get('tabs'):
        return base_dst
    one_tab = types.SimpleNamespace(
        id=0,
        title='',
        name='',
        created_in_session_name=cur_src_ws.get('session_name', ''),
        active_window=src_win,
        windows=[src_win],
        current_layout=None,
        _current_layout_name='splits',
    )
    one_tm = types.SimpleNamespace(tabs=[one_tab], active_tab=one_tab)
    src_only = shpool_mux.serialize_tab_manager_to_workspace(one_tm, cur_src_ws, shpool_state)
    if src_only is None or not src_only.get('tabs') or not src_only['tabs'][0].get('panes'):
        return base_dst

    dst_sn = (cur_dst_ws.get('session_name') or '').strip() or shpool_state.make_kitty_session_name(
        cur_dst_ws['host'], cur_dst_ws['ws_id']
    )
    dst_host = cur_dst_ws['host']
    dst_ws_id = cur_dst_ws['ws_id']
    dst_tab_obj = next(
        (t for t in getattr(cur_dst_tm, 'tabs', ()) if getattr(t, 'id', None) == dst_tab_id),
        None,
    )
    dst_tab_sessions = {
        ((registry.resolve_pane_identity(w) or {}).get('session') or '').strip()
        for w in getattr(dst_tab_obj, 'windows', ())
        if not getattr(w, 'destroyed', False) and not registry.is_placeholder_window(w)
    }
    dst_tab_sessions.discard('')

    target_idx: int | None = None
    if dst_tab_sessions:
        for idx, t_entry in enumerate(base_dst['tabs']):
            entry_sessions = {
                (p.get('shpool_session') or p.get('session') or '').strip()
                for p in (t_entry.get('panes') or [])
            }
            if entry_sessions & dst_tab_sessions:
                target_idx = idx
                break
    if target_idx is None:
        dst_tabs_serialized = [
            t for t in getattr(cur_dst_tm, 'tabs', ())
            if shpool_mux._tab_belongs_to_session(t, dst_sn, dst_host, dst_ws_id, shpool_state)
            and any(
                not getattr(w, 'destroyed', False) and not registry.is_placeholder_window(w)
                for w in getattr(t, 'windows', ())
            )
        ]
        for idx, t in enumerate(dst_tabs_serialized):
            if getattr(t, 'id', None) == dst_tab_id:
                target_idx = idx
                break
    if target_idx is None or target_idx >= len(base_dst['tabs']):
        return base_dst

    out = dict(base_dst)
    out_tabs = [dict(t) for t in base_dst['tabs']]
    t_entry = dict(out_tabs[target_idx])
    panes = [dict(p) for p in (t_entry.get('panes') or [])]
    max_pid = max((int(p.get('id') or 0) for p in panes), default=0)
    moved_pane = dict(src_only['tabs'][0]['panes'][0])
    moved_pane['id'] = max_pid + 1
    panes.append(moved_pane)
    t_entry['panes'] = panes
    t_entry['active_pane_id'] = moved_pane['id']
    cur_ln = str(t_entry.get('layout_name') or '')
    t_entry['layout_name'] = cur_ln if cur_ln.startswith('splits') else 'splits:split_axis=vertical'
    t_entry['layout_state'] = {}
    out_tabs[target_idx] = t_entry
    out['tabs'] = out_tabs
    out['active_tab_idx'] = target_idx
    return out


def _apply_local_pane_to_tab_move(
    boss: Any,
    *,
    src_ow: int,
    dst_ow: int,
    src_win_id: int,
    dst_tab_id: int,
    cur_src_key: str,
    dst_key: str,
    is_final_pane_of_ws: bool,
    cur_src_ws: dict[str, Any] | None,
    cur_dst_ws: dict[str, Any] | None,
) -> bool:
    """Apply Kitty `_move_window_to` + registry rekey on the main thread."""
    cur_src_tm = boss.os_window_map.get(src_ow)
    cur_dst_tm = boss.os_window_map.get(dst_ow)
    if cur_src_tm is None or cur_dst_tm is None:
        return False
    src_win = boss.window_id_map.get(src_win_id)
    if src_win is None or getattr(src_win, 'destroyed', False):
        return False
    dst_tab = next((t for t in getattr(cur_dst_tm, 'tabs', ()) if getattr(t, 'id', None) == dst_tab_id), None)
    if dst_tab is None:
        return False
    src_tab = src_win.tabref() if hasattr(src_win, 'tabref') else None
    if src_tab is dst_tab:
        return False

    cur_dst_ws_set = _os_win_ws_set(dst_ow)
    eff_dst_sn = (
        cur_dst_ws['session_name']
        if cur_dst_ws is not None
        else _adopt_local_session_name(cur_dst_tm, cur_dst_ws_set)
    )
    same_session = (dst_ow == src_ow and dst_key == cur_src_key)

    with suppress(Exception):
        dst_tab.goto_layout('splits')
    boss._move_window_to(window=src_win, target_tab_id=dst_tab.id, target_os_window_id=dst_ow)

    if same_session:
        if eff_dst_sn and (getattr(src_win, 'created_in_session_name', None) or '') != eff_dst_sn:
            with suppress(Exception):
                src_win.created_in_session_name = eff_dst_sn
    else:
        registry.transfer_panes_workspace(
            [src_win],
            dst_host=(cur_dst_ws['host'] if cur_dst_ws is not None else ''),
            dst_ws_id=(cur_dst_ws['ws_id'] if cur_dst_ws is not None else ''),
            dst_ws_name=((cur_dst_ws.get('ws_name') or cur_dst_ws['ws_id']) if cur_dst_ws is not None else ''),
            dst_session_name=eff_dst_sn,
            tab=None,
        )
        if is_final_pane_of_ws and cur_src_ws is not None:
            ws_sync.clear_workspace(cur_src_ws['host'], cur_src_ws['ws_id'])
            shpool_state.unregister_os_window_workspace(src_ow, cur_src_key)
            ws_sync.save_desired_open_workspaces()

    with suppress(Exception):
        cur_dst_tm.set_active_tab(dst_tab)
    if not getattr(src_win, 'destroyed', False):
        with suppress(Exception):
            boss.set_active_window(src_win)
    if not same_session and eff_dst_sn and dst_key != registry.LOCAL_SESSION_KEY:
        with suppress(Exception):
            from kitty.session import append_to_session_history
            append_to_session_history(eff_dst_sn)
    if dst_ow != src_ow:
        common.focus_os_window_safe(dst_ow)
    with suppress(Exception):
        shpool_state.sync_tab_bar_filter(boss)
    with suppress(Exception):
        cur_src_tm.mark_tab_bar_dirty()
    if cur_dst_tm is not cur_src_tm:
        with suppress(Exception):
            cur_dst_tm.mark_tab_bar_dirty()
    return True


def _mark_all_tab_bars_dirty(boss: Any) -> None:
    if boss is None:
        return
    with suppress(Exception):
        shpool_state.sync_tab_bar_filter(boss)
    with suppress(Exception):
        telemetry.sync_all_tab_bars(boss)
    for tm in getattr(boss, 'all_tab_managers', ()) or ():
        with suppress(Exception):
            tm.mark_tab_bar_dirty()


def _promote_overlay_window(
    boss: Any,
    window: Any,
    dst_tm: Any,
    dst_tab: Any,
    *,
    explicit_session_name: str = '',
) -> None:
    """Promote a popped overlay window into a first-class pane/tab in `dst_tm`/`dst_tab`."""
    uv = getattr(window, 'user_vars', None)
    if isinstance(uv, dict):
        for k in registry.OVERLAY_PANEL_VARS:
            uv.pop(k, None)
        uv.pop('kmux_aux_pane', None)
    wid = getattr(window, 'id', None)
    registry.clear_pane_aux(wid)

    dst_ow = getattr(dst_tm, 'os_window_id', None)
    dst_ws_set = _os_win_ws_set(dst_ow)
    raw_sname = (explicit_session_name or shpool_state.tab_session_name(dst_tab) or '').strip()
    dst_key = registry.canonical_session_key(raw_sname, dst_ws_set)
    dst_ws = (
        shpool_state.get_os_window_workspace(dst_ow, dst_key)
        if (dst_ow is not None and dst_key != registry.LOCAL_SESSION_KEY)
        else None
    )
    eff_sname = raw_sname if dst_key != registry.LOCAL_SESSION_KEY else _adopt_local_session_name(dst_tm, dst_ws_set)

    with suppress(Exception):
        if (getattr(window, 'created_in_session_name', None) or '') != eff_sname:
            window.created_in_session_name = eff_sname
    if explicit_session_name:
        with suppress(Exception):
            if (getattr(dst_tab, 'created_in_session_name', None) or '') != eff_sname:
                dst_tab.created_in_session_name = eff_sname

    ident = registry.resolve_pane_identity(window, register=False) or {}
    pane_sess = (ident.get('session') or '').strip()
    if dst_ws is not None:
        ws_host = (dst_ws.get('host') or '').strip()
        ws_id = (dst_ws.get('ws_id') or '').strip()
        ws_name = (dst_ws.get('ws_name') or ws_id).strip()
        if isinstance(uv, dict):
            if ws_host:
                uv['shpool_host'] = ws_host
            if ws_id:
                uv['shpool_ws_id'] = ws_id
                uv['shpool_ws_name'] = ws_name
        if wid is not None:
            registry.update_pane_workspace(
                int(wid),
                ws_id=ws_id,
                ws_name=ws_name,
                host=ws_host or None,
                session=pane_sess or None,
            )

    if dst_ow is not None:
        with suppress(Exception):
            from kitty.fast_data_types import focus_os_window
            focus_os_window(int(dst_ow))
    with suppress(Exception):
        dst_tm.set_active_tab(dst_tab)
    with suppress(Exception):
        dst_tab.set_active_window(window)
    with suppress(Exception):
        boss.set_active_window(window)

    _mark_all_tab_bars_dirty(boss)
    if dst_ws is not None and dst_ow is not None and pane_sess:
        ws_sync.schedule_save(boss, dst_ow, session_name=dst_key)


def _pop_overlay_to_tab(
    boss: Any,
    src_tab: Any,
    overlay_win: Any,
    dst_tm: Any,
    dst_tab: Any,
    *,
    next_to: Any = None,
    horizontal: bool = True,
    after: bool = True,
    move_edge: str = '',
    new_tab_session_name: str = '',
) -> None:
    """Detach ONLY `overlay_win` (floating or in-pane) and attach it into `dst_tab`."""
    is_panel = registry.is_overlay_panel_window(overlay_win)
    dst_ow = getattr(dst_tm, 'os_window_id', None)
    dst_ws_set = _os_win_ws_set(dst_ow)
    dst_raw_sn = (new_tab_session_name or shpool_state.tab_session_name(dst_tab) or '').strip()
    dst_key = registry.canonical_session_key(dst_raw_sn, dst_ws_set)
    dst_ws = (
        shpool_state.get_os_window_workspace(dst_ow, dst_key)
        if (dst_ow is not None and dst_key != registry.LOCAL_SESSION_KEY)
        else None
    )

    if dst_ws is not None and dst_ow is not None:
        shpool_state.set_os_window_detaching(dst_ow, True, session_name=dst_key)
    try:
        suppress_ctx = (
            boss.suppress_focus_change_events()
            if hasattr(boss, 'suppress_focus_change_events')
            else nullcontext()
        )
        with suppress_ctx:
            dst_has_wins = any(
                not getattr(w, 'destroyed', False) for w in (getattr(dst_tab, 'windows', ()) or ())
            )
            if dst_has_wins:
                with suppress(Exception):
                    dst_tab.goto_layout('splits')
            src_tab.remove_window(overlay_win, destroy=False, do_post_removal_update=True)
            ctl_server.release_in_tab_overlay(
                boss,
                getattr(overlay_win, 'id', None),
                restore_layout=(dst_tab is not src_tab),
                restore_focus=(dst_tab is not src_tab),
            )
            if (
                next_to is not None
                and not getattr(next_to, 'destroyed', False)
                and hasattr(dst_tab, 'attach_window_at_edge')
            ):
                dst_tab.attach_window_at_edge(overlay_win, next_to, horizontal, after)
            else:
                dst_tab.attach_window(overlay_win)
            if is_panel and hasattr(boss, '_cleanup_tab_after_window_removal'):
                boss._cleanup_tab_after_window_removal(src_tab)
        _promote_overlay_window(
            boss,
            overlay_win,
            dst_tm,
            dst_tab,
            explicit_session_name=new_tab_session_name,
        )
        if move_edge:
            with suppress(Exception):
                dst_tab.goto_layout('splits')
                dst_tab.layout_action('move_to_screen_edge', (move_edge,))
    finally:
        if dst_ws is not None and dst_ow is not None:
            shpool_state.set_os_window_detaching(dst_ow, False, session_name=dst_key)


def _handle_overlay_pane_geometry(
    action: str,
    args: list[str],
    target_window_id: int,
    boss: Any,
    window: Any,
    tab: Any,
) -> None:
    """Handle `move_pane_next_to`, `move_pane_edge`, `break_pane`, and `join_pane` for overlays."""
    src_tab = (window.tabref() if hasattr(window, 'tabref') else None) or tab
    if src_tab is None:
        return
    caller = registry.find_overlay_caller(boss, window, src_tab)
    if caller is None:
        common.notify(boss, target_window_id, 'Pop Overlay', 'No target workspace window found')
        return
    dst_tm, caller_tab, caller_win = caller
    caller_ow = getattr(dst_tm, 'os_window_id', None)
    caller_sname = shpool_state.tab_session_name(caller_tab)

    if action == 'move_pane_next_to':
        raw_dir = (args[2] if len(args) > 2 else '').strip().lower()
        spec = _MOVE_NEXT_TO_DIRS.get(raw_dir)
        if spec is None:
            return
        horizontal, after, _arrow, _phrase = spec
        _pop_overlay_to_tab(
            boss,
            src_tab,
            window,
            dst_tm,
            caller_tab,
            next_to=caller_win,
            horizontal=horizontal,
            after=after,
        )
        return

    if action == 'move_pane_edge':
        raw_dir = (args[2] if len(args) > 2 else '').strip().lower()
        edge = {'left': 'left', 'right': 'right', 'up': 'top', 'top': 'top', 'down': 'bottom', 'bottom': 'bottom'}.get(raw_dir)
        if not edge:
            return
        spec = _MOVE_NEXT_TO_DIRS.get(raw_dir) or (True, True, '→', 'right of')
        horizontal, after, _arrow, _phrase = spec
        _pop_overlay_to_tab(
            boss,
            src_tab,
            window,
            dst_tm,
            caller_tab,
            next_to=caller_win,
            horizontal=horizontal,
            after=after,
            move_edge=edge,
        )
        return

    if action == 'break_pane':
        with suppress(Exception):
            if getattr(dst_tm, 'active_tab', None) is not caller_tab:
                dst_tm.set_active_tab(caller_tab)
        new_tab = dst_tm.new_tab(empty_tab=True, location='neighbor')
        if new_tab is None:
            return
        _pop_overlay_to_tab(
            boss,
            src_tab,
            window,
            dst_tm,
            new_tab,
            new_tab_session_name=caller_sname,
        )
        return

    # join_pane <prev|next|1..9>
    direction = (args[2] if len(args) > 2 else 'prev').strip().lower()
    ws_set_j = _os_win_ws_set(caller_ow)
    cur_tab_key = registry.canonical_session_key(caller_sname, ws_set_j)
    all_vis = list(getattr(dst_tm, 'tabs_to_be_shown_in_tab_bar', ()) or getattr(dst_tm, 'tabs', ()))
    visible_tabs = [t for t in all_vis if registry.canonical_session_key(shpool_state.tab_session_name(t), ws_set_j) == cur_tab_key]
    if not visible_tabs:
        return
    if direction.isdigit():
        want_num = int(direction)
        if want_num < 1 or want_num > len(visible_tabs):
            common.notify(boss, target_window_id, 'Pop Overlay', f'No tab {want_num} in current session (only {len(visible_tabs)})')
            return
        target_tab = visible_tabs[want_num - 1]
    else:
        if len(visible_tabs) <= 1:
            target_tab = visible_tabs[0]
        else:
            delta = 1 if direction in ('next', 'right', '+1', '>', '.') else -1
            try:
                cur_idx = visible_tabs.index(caller_tab)
            except ValueError:
                cur_idx = 0
            target_tab = visible_tabs[(cur_idx + delta) % len(visible_tabs)]
    _pop_overlay_to_tab(
        boss,
        src_tab,
        window,
        dst_tm,
        target_tab,
        next_to=(caller_win if target_tab is caller_tab else None),
    )


def handle_toggle_overlay_float(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    """Live toggle an overlay between floating `os-panel` and in-pane `--type=overlay`."""
    mappings = getattr(boss, 'mappings', None)
    if mappings is not None and hasattr(mappings, 'pop_keyboard_mode_if_is'):
        with suppress(Exception):
            mappings.pop_keyboard_mode_if_is('move_pane')
    if window is None or getattr(window, 'destroyed', False):
        return
    src_tab = (window.tabref() if hasattr(window, 'tabref') else None) or tab
    if src_tab is None:
        return

    if registry.is_overlay_panel_window(window):
        caller = registry.find_overlay_caller(boss, window, src_tab)
        if caller is None:
            common.notify(boss, target_window_id, 'Toggle Overlay', 'Originating pane is no longer open')
            return
        dst_tm, caller_tab, caller_win = caller
        caller_ow = getattr(dst_tm, 'os_window_id', None)
        caller_sname = shpool_state.tab_session_name(caller_tab)
        want_in_tab = registry.is_in_tab_overlay_window(window)
        in_tab_prep = (
            ctl_server._prepare_in_tab_overlay(
                caller_tab,
                getattr(caller_tab, 'active_window', None),
                allow_stack_switch=True,
            )
            if want_in_tab
            else None
        )
        suppress_ctx = (
            boss.suppress_focus_change_events()
            if hasattr(boss, 'suppress_focus_change_events')
            else nullcontext()
        )
        try:
            with suppress_ctx:
                src_tab.remove_window(window, destroy=False, do_post_removal_update=True)
                caller_tab.attach_window(window, overlay_for=caller_win.id)
                if hasattr(boss, '_cleanup_tab_after_window_removal'):
                    boss._cleanup_tab_after_window_removal(src_tab)
        except Exception:
            if in_tab_prep is not None:
                ctl_server._rollback_in_tab_overlay(caller_tab, in_tab_prep)
            raise
        if in_tab_prep is not None:
            ctl_server.register_in_tab_overlay(boss, caller_tab, caller_win, window, in_tab_prep)
        uv = getattr(window, 'user_vars', None)
        if isinstance(uv, dict):
            uv.pop('kmux_ephemeral_panel', None)
            uv.pop('kmux_overlay_bar', None)
            uv.pop('kmux_return_os_wid', None)
            uv.pop('hide_tab_bar', None)
            uv['kmux_aux_pane'] = '1'
            uv['kmux_caller_wid'] = str(caller_win.id)
        with suppress(Exception):
            if caller_sname and (getattr(window, 'created_in_session_name', None) or '') != caller_sname:
                window.created_in_session_name = caller_sname
        if caller_ow is not None:
            with suppress(Exception):
                from kitty.fast_data_types import focus_os_window
                focus_os_window(int(caller_ow))
        with suppress(Exception):
            dst_tm.set_active_tab(caller_tab)
        with suppress(Exception):
            caller_tab.set_active_window(window)
        with suppress(Exception):
            boss.set_active_window(window)
        _mark_all_tab_bars_dirty(boss)
        return

    if registry.is_in_pane_overlay_window(src_tab, window):
        if not ctl_server._can_use_os_panel():
            common.notify(boss, target_window_id, 'Toggle Overlay', 'Floating os-panel is not supported on this platform')
            return
        parent_win = registry.in_pane_overlay_parent(src_tab, window)
        ref_win = parent_win or window
        src_ow = shpool_state.os_window_id_for_window(ref_win)
        uv_cur = getattr(window, 'user_vars', None) or {}
        size_req: dict[str, Any] = {}
        if uv_cur.get('kmux_overlay_cols'):
            size_req['columns'] = uv_cur['kmux_overlay_cols']
        if uv_cur.get('kmux_overlay_lines'):
            size_req['lines'] = uv_cur['kmux_overlay_lines']
        panel_opts, return_os_wid = ctl_server.build_overlay_panel_opts(boss, ref_win, src_ow, size_req)
        from kitty.launch import layer_shell_config_from_panel_opts
        lsc = layer_shell_config_from_panel_opts(panel_opts)
        panel_os_wid = boss.add_os_panel(lsc)
        panel_tm = (getattr(boss, 'os_window_map', None) or {}).get(panel_os_wid)
        if panel_tm is None:
            return
        panel_tab = panel_tm.new_tab(empty_tab=True)
        if panel_tab is None:
            return
        suppress_ctx = (
            boss.suppress_focus_change_events()
            if hasattr(boss, 'suppress_focus_change_events')
            else nullcontext()
        )
        with suppress_ctx:
            src_tab.remove_window(window, destroy=False, do_post_removal_update=True)
            ctl_server.release_in_tab_overlay(
                boss,
                getattr(window, 'id', None),
                restore_layout=True,
                restore_focus=True,
            )
            panel_tab.attach_window(window)
        uv = getattr(window, 'user_vars', None)
        if isinstance(uv, dict):
            uv['kmux_ephemeral_panel'] = '1'
            uv['kmux_overlay_bar'] = '1'
            uv['kmux_aux_pane'] = '1'
            uv.pop('hide_tab_bar', None)
            if parent_win is not None and getattr(parent_win, 'id', None) is not None:
                uv['kmux_caller_wid'] = str(int(parent_win.id))
            if return_os_wid is not None:
                uv['kmux_return_os_wid'] = str(int(return_os_wid))
        with suppress(Exception):
            telemetry.apply_tab_bar_visibility_for_tm(panel_tm, False)
        with suppress(Exception):
            from kitty.fast_data_types import focus_os_window
            focus_os_window(int(panel_os_wid))
        with suppress(Exception):
            panel_tab.set_active_window(window)
        with suppress(Exception):
            boss.set_active_window(window)
        _mark_all_tab_bars_dirty(boss)
        return

    common.notify(boss, target_window_id, 'Toggle Overlay', 'Current pane is not an overlay')


def _join_pane_into_target_tab(
    boss: Any,
    target_window_id: int,
    src_win: Any,
    dst_ow: int,
    dst_tab_id: int,
) -> None:
    """Move `src_win` into `(dst_ow, dst_tab_id)` with same-host guard and atomic cross-ws transfer."""
    if src_win is None or getattr(src_win, 'destroyed', False):
        return
    if registry.is_placeholder_window(src_win):
        common.notify(boss, target_window_id, 'Move Pane', 'Cannot move a taken-over/placeholder pane')
        return
    src_tab = src_win.tabref() if hasattr(src_win, 'tabref') else None
    if src_tab is None:
        return
    if registry.is_overlay_window(src_win, src_tab):
        dst_tm = boss.os_window_map.get(dst_ow)
        if dst_tm is None:
            return
        dst_tab = next((t for t in getattr(dst_tm, 'tabs', ()) if getattr(t, 'id', None) == dst_tab_id), None)
        if dst_tab is None:
            common.notify(boss, target_window_id, 'Pop Overlay', 'Destination tab is no longer open')
            return
        caller = registry.find_overlay_caller(boss, src_win, src_tab)
        caller_win = caller[2] if (caller is not None and caller[1] is dst_tab) else None
        _pop_overlay_to_tab(boss, src_tab, src_win, dst_tm, dst_tab, next_to=caller_win)
        return
    src_ow = shpool_state.os_window_id_for_window(src_win) or getattr(boss.active_tab_manager, 'os_window_id', None)
    if src_ow is None:
        return
    src_tm = boss.os_window_map.get(src_ow)
    dst_tm = boss.os_window_map.get(dst_ow)
    if src_tm is None or dst_tm is None:
        return
    dst_tab = next((t for t in getattr(dst_tm, 'tabs', ()) if getattr(t, 'id', None) == dst_tab_id), None)
    if dst_tab is None:
        common.notify(boss, target_window_id, 'Move Pane', 'Destination tab is no longer open')
        return
    if dst_tab is src_tab:
        common.notify(boss, target_window_id, 'Move Pane', 'Pane is already in that tab')
        return
    dst_live = [w for w in getattr(dst_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
    if not dst_live or any(registry.is_placeholder_window(w) for w in dst_live):
        common.notify(boss, target_window_id, 'Move Pane', 'Cannot move pane into a taken-over/placeholder tab')
        return

    src_ws_set = _os_win_ws_set(src_ow)
    dst_ws_set = _os_win_ws_set(dst_ow)
    src_key = registry.canonical_session_key(shpool_state.tab_session_name(src_tab), src_ws_set)
    dst_key = registry.canonical_session_key(shpool_state.tab_session_name(dst_tab), dst_ws_set)
    src_ws = shpool_state.get_os_window_workspace(src_ow, src_key) if src_key != registry.LOCAL_SESSION_KEY else None
    dst_ws = shpool_state.get_os_window_workspace(dst_ow, dst_key) if dst_key != registry.LOCAL_SESSION_KEY else None
    if (src_ws is not None and src_ws.get('detached')) or (dst_ws is not None and dst_ws.get('detached')):
        common.notify(boss, target_window_id, 'Move Pane', 'Cannot move pane across a detached/taken-over workspace')
        return

    src_host = (src_ws.get('host') if src_ws else 'local') or 'local'
    dst_host = (dst_ws.get('host') if dst_ws else 'local') or 'local'
    if src_host != dst_host:
        common.notify(boss, target_window_id, 'Move Pane', f'Cannot move pane across hosts ({src_host} → {dst_host})')
        return
    pane_ident = registry.resolve_pane_identity(src_win) or {}
    pane_host = (pane_ident.get('host') or 'local').strip() or 'local'
    pane_sess = (pane_ident.get('session') or '').strip()
    if dst_ws is not None or src_ws is not None:
        if pane_host != dst_host:
            common.notify(boss, target_window_id, 'Move Pane', f'Cannot move pane across hosts ({pane_host} → {dst_host})')
            return
    if dst_ws is not None and not pane_sess:
        common.notify(boss, target_window_id, 'Move Pane', 'Cannot move an unmanaged local pane into a workspace')
        return

    src_win_id = getattr(src_win, 'id', None)
    if src_win_id is None:
        return

    # Fast path: same session/workspace in the same OS window
    if dst_ow == src_ow and dst_key == src_key:
        if src_ws is not None:
            shpool_state.set_os_window_detaching(src_ow, True, session_name=src_key)
        try:
            _apply_local_pane_to_tab_move(
                boss,
                src_ow=src_ow,
                dst_ow=dst_ow,
                src_win_id=src_win_id,
                dst_tab_id=dst_tab_id,
                cur_src_key=src_key,
                dst_key=dst_key,
                is_final_pane_of_ws=False,
                cur_src_ws=src_ws,
                cur_dst_ws=dst_ws,
            )
        finally:
            if src_ws is not None:
                shpool_state.set_os_window_detaching(src_ow, False, session_name=src_key)
        if src_ws is not None:
            ws_sync.schedule_save(boss, src_ow, session_name=src_key)
        return

    if dst_ws is not None and src_ws is not None and dst_ws['ws_id'] == src_ws['ws_id']:
        return

    src_tabs = [
        t for t in getattr(src_tm, 'tabs', ())
        if registry.canonical_session_key(shpool_state.tab_session_name(t), src_ws_set) == src_key
    ]
    live_src_tab_wins = [w for w in getattr(src_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
    is_final_initial = (src_ws is not None) and (len(src_tabs) <= 1) and (len(live_src_tab_wins) <= 1)

    def _execute_pane_move() -> None:
        cur_src_tm = boss.os_window_map.get(src_ow)
        cur_dst_tm = boss.os_window_map.get(dst_ow)
        if cur_src_tm is None or cur_dst_tm is None:
            return
        cur_src_win = boss.window_id_map.get(src_win_id)
        if cur_src_win is None or getattr(cur_src_win, 'destroyed', False) or registry.is_placeholder_window(cur_src_win):
            return
        cur_src_tab = cur_src_win.tabref() if hasattr(cur_src_win, 'tabref') else None
        cur_dst_tab = next((t for t in getattr(cur_dst_tm, 'tabs', ()) if getattr(t, 'id', None) == dst_tab_id), None)
        if cur_src_tab is None or cur_dst_tab is None or cur_src_tab is cur_dst_tab:
            return
        cur_src_ws_set = _os_win_ws_set(src_ow)
        cur_dst_ws_set = _os_win_ws_set(dst_ow)
        cur_src_key = registry.canonical_session_key(shpool_state.tab_session_name(cur_src_tab), cur_src_ws_set)
        cur_dst_key = registry.canonical_session_key(shpool_state.tab_session_name(cur_dst_tab), cur_dst_ws_set)
        cur_src_ws = shpool_state.get_os_window_workspace(src_ow, cur_src_key) if cur_src_key != registry.LOCAL_SESSION_KEY else None
        cur_dst_ws = shpool_state.get_os_window_workspace(dst_ow, cur_dst_key) if cur_dst_key != registry.LOCAL_SESSION_KEY else None
        if (cur_src_ws is not None and cur_src_ws.get('detached')) or (cur_dst_ws is not None and cur_dst_ws.get('detached')):
            common.notify(boss, target_window_id, 'Move Pane', 'Workspace became detached; move cancelled')
            return
        cur_src_host = (cur_src_ws.get('host') if cur_src_ws else 'local') or 'local'
        cur_dst_host = (cur_dst_ws.get('host') if cur_dst_ws else 'local') or 'local'
        if cur_src_host != cur_dst_host:
            common.notify(boss, target_window_id, 'Move Pane', f'Cannot move pane across hosts ({cur_src_host} → {cur_dst_host})')
            return

        cur_src_tabs = [
            t for t in getattr(cur_src_tm, 'tabs', ())
            if registry.canonical_session_key(shpool_state.tab_session_name(t), cur_src_ws_set) == cur_src_key
        ]
        cur_live_tab_wins = [w for w in getattr(cur_src_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
        is_final_pane = (cur_src_ws is not None) and (len(cur_src_tabs) <= 1) and (len(cur_live_tab_wins) <= 1)
        cur_sess = ((registry.resolve_pane_identity(cur_src_win) or {}).get('session') or '').strip()

        if cur_src_ws is not None and cur_sess:
            t_host = cur_src_ws['host']
            t_src_id = cur_src_ws['ws_id']
            t_dst_id = cur_dst_ws['ws_id'] if cur_dst_ws is not None else ''
            t_cid = cur_src_ws['client_id']
            projected_dst = (
                _project_pane_into_dst_payload(cur_dst_tm, cur_dst_ws, dst_tab_id, cur_src_win, cur_src_ws)
                if cur_dst_ws is not None
                else None
            )
            shpool_state.set_os_window_detaching(src_ow, True, session_name=cur_src_key)
            if cur_dst_ws is not None:
                shpool_state.set_os_window_detaching(dst_ow, True, session_name=cur_dst_key)

            def _on_pane_transfer_done(res: Any, exc: BaseException | None) -> None:
                try:
                    ok_tr = exc is None and isinstance(res, tuple) and bool(res[0])
                    if not ok_tr:
                        err_msg = str(exc) if exc is not None else (str(res[2]) if isinstance(res, tuple) and len(res) > 2 else 'transfer failed')
                        common.notify(boss, target_window_id, f'Transfer failed ({t_host})', err_msg)
                        return
                    data = res[1] if isinstance(res[1], dict) else {}
                    applied = _apply_local_pane_to_tab_move(
                        boss,
                        src_ow=src_ow,
                        dst_ow=dst_ow,
                        src_win_id=src_win_id,
                        dst_tab_id=dst_tab_id,
                        cur_src_key=cur_src_key,
                        dst_key=cur_dst_key,
                        is_final_pane_of_ws=is_final_pane,
                        cur_src_ws=cur_src_ws,
                        cur_dst_ws=cur_dst_ws,
                    )
                    if not applied:
                        return
                    ws_sync.reset_saved_sig(t_host, t_src_id)
                    if t_dst_id:
                        ws_sync.reset_saved_sig(t_host, t_dst_id)
                    if not is_final_pane:
                        if isinstance(data.get('src_rev'), int):
                            registry.update_workspace_rev(src_ow, data['src_rev'], session_name=cur_src_key)
                        ws_sync.schedule_save(boss, src_ow, session_name=cur_src_key)
                    if cur_dst_ws is not None:
                        if isinstance(data.get('dst_rev'), int):
                            registry.update_workspace_rev(dst_ow, data['dst_rev'], session_name=cur_dst_key)
                        ws_sync.schedule_save(boss, dst_ow, session_name=cur_dst_key)
                finally:
                    if cur_dst_ws is not None:
                        shpool_state.set_os_window_detaching(dst_ow, False, session_name=cur_dst_key)
                    if not is_final_pane or shpool_state.get_os_window_workspace(src_ow, cur_src_key) is not None:
                        shpool_state.set_os_window_detaching(src_ow, False, session_name=cur_src_key)

            mainthread.run_async(
                lambda: shpool_mux.transfer_panes(
                    t_host, t_src_id, t_dst_id, [cur_sess], t_cid, dst_payload=projected_dst
                ),
                _on_pane_transfer_done,
                name=f'kitty-mux-pane-transfer-{t_src_id}',
            )
            return

        # Non-remote-transfer path (e.g. unmanaged local pane across OS windows)
        if cur_src_ws is not None:
            shpool_state.set_os_window_detaching(src_ow, True, session_name=cur_src_key)
        if cur_dst_ws is not None:
            shpool_state.set_os_window_detaching(dst_ow, True, session_name=cur_dst_key)
        try:
            applied = _apply_local_pane_to_tab_move(
                boss,
                src_ow=src_ow,
                dst_ow=dst_ow,
                src_win_id=src_win_id,
                dst_tab_id=dst_tab_id,
                cur_src_key=cur_src_key,
                dst_key=cur_dst_key,
                is_final_pane_of_ws=is_final_pane,
                cur_src_ws=cur_src_ws,
                cur_dst_ws=cur_dst_ws,
            )
        finally:
            if cur_dst_ws is not None:
                shpool_state.set_os_window_detaching(dst_ow, False, session_name=cur_dst_key)
            if cur_src_ws is not None and shpool_state.get_os_window_workspace(src_ow, cur_src_key) is not None:
                shpool_state.set_os_window_detaching(src_ow, False, session_name=cur_src_key)
        if not applied:
            return
        if is_final_pane and cur_src_ws is not None:
            e_host, e_src_id, e_cid = cur_src_ws['host'], cur_src_ws['ws_id'], cur_src_ws['client_id']
            mainthread.run_async(
                lambda: shpool_mux.delete_workspace_if_owner(e_host, e_src_id, e_cid),
                lambda _r, _e: None,
                name=f'kitty-mux-del-empty-{e_src_id}',
            )
        if cur_dst_ws is not None:
            ws_sync.schedule_save(boss, dst_ow, session_name=cur_dst_key)

    if is_final_initial and src_ws is not None:
        ws_label = src_ws.get('ws_name') or src_ws['ws_id']
        dst_label = (dst_ws.get('ws_name') or dst_ws['ws_id']) if dst_ws else 'local'
        boss.confirm(
            f"Move final pane to '{dst_label}' and DELETE empty workspace '{ws_label}' on {src_host}?",
            lambda confirmed: _execute_pane_move() if confirmed else None,
            window=src_win,
            title='Move Final Pane',
        )
        return
    _execute_pane_move()


def handle_join_pane_to_tab(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    """Kitten action `join_pane_to_tab <src_window_id> <dst_os_wid> <dst_tab_id>`."""
    if len(args) < 5:
        return
    raw_src_wid, raw_dst_ow, raw_dst_tid = args[2].strip(), args[3].strip(), args[4].strip()
    if not (raw_src_wid.isdigit() and raw_dst_ow.isdigit() and raw_dst_tid.isdigit()):
        return
    src_win = boss.window_id_map.get(int(raw_src_wid)) or window
    _join_pane_into_target_tab(boss, target_window_id, src_win, int(raw_dst_ow), int(raw_dst_tid))


def handle_join_pane_pick(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    """Open the instant floating fuzzy tab finder pre-filtered to eligible same-host target tabs."""
    if window is None or getattr(window, 'destroyed', False):
        return
    if registry.is_placeholder_window(window):
        common.notify(boss, target_window_id, 'Move Pane', 'Cannot move a taken-over/placeholder pane')
        return
    src_tab = (window.tabref() if hasattr(window, 'tabref') else None) or tab
    if src_tab is None:
        return
    is_overlay = registry.is_overlay_window(window, src_tab)
    ref_tab = src_tab
    ref_win = window
    src_ow = shpool_state.os_window_id_for_window(window) or getattr(boss.active_tab_manager, 'os_window_id', None)
    if is_overlay:
        caller = registry.find_overlay_caller(boss, window, src_tab)
        if caller is None:
            common.notify(boss, target_window_id, 'Pop Overlay', 'No target workspace window found')
            return
        src_ow = getattr(caller[0], 'os_window_id', None)
        ref_tab = caller[1]
        ref_win = caller[2]
    if src_ow is None:
        return
    src_ws_set = _os_win_ws_set(src_ow)
    src_key = registry.canonical_session_key(shpool_state.tab_session_name(ref_tab), src_ws_set)
    src_ws = shpool_state.get_os_window_workspace(src_ow, src_key) if src_key != registry.LOCAL_SESSION_KEY else None
    if src_ws is not None and src_ws.get('detached'):
        common.notify(boss, target_window_id, 'Move Pane', 'Cannot move a pane out of a detached workspace')
        return
    src_host = (src_ws.get('host') if src_ws else 'local') or 'local'
    pane_ident = registry.resolve_pane_identity(window) or {}
    pane_host = (pane_ident.get('host') or pane_ident.get('ctl_host') or src_host or 'local').strip() or 'local'
    pane_sess = (pane_ident.get('session') or '').strip()

    from . import actions_nav
    all_tabs = actions_nav._build_tabs_snapshot(boss, src_ow)

    # Order: (0) current session tabs first, (1) other same-host sessions in current OS window,
    # (2) same-host sessions in other OS windows.
    src_tab_id = getattr(ref_tab, 'id', None)
    cur_sess_tabs: list[dict[str, Any]] = []
    same_win_other_tabs: list[dict[str, Any]] = []
    other_win_tabs: list[dict[str, Any]] = []
    src_label = ''

    cur_tm = boss.os_window_map.get(src_ow)
    all_vis_cur = list(getattr(cur_tm, 'tabs_to_be_shown_in_tab_bar', ()) or getattr(cur_tm, 'tabs', ())) if cur_tm else []
    cur_sess_pos_by_tid: dict[int, int] = {}
    pos_i = 0
    for vt in all_vis_cur:
        if registry.canonical_session_key(shpool_state.tab_session_name(vt), src_ws_set) == src_key:
            pos_i += 1
            vt_id = getattr(vt, 'id', None)
            if vt_id is not None:
                cur_sess_pos_by_tid[int(vt_id)] = pos_i

    for entry in all_tabs:
        e_tid = entry.get('tab_id')
        if e_tid == src_tab_id and not is_overlay:
            src_label = str(entry.get('label') or entry.get('title') or '').strip()
            continue
        e_ow = int(entry.get('os_wid') or 0)
        e_sn = str(entry.get('session_name') or registry.LOCAL_SESSION_KEY)
        cand_ws = shpool_state.get_os_window_workspace(e_ow, e_sn) if e_sn != registry.LOCAL_SESSION_KEY else None
        if cand_ws is not None and cand_ws.get('detached'):
            continue
        cand_host = (cand_ws.get('host') if cand_ws else 'local') or 'local'
        if cand_host != src_host:
            continue
        if cand_ws is not None and not pane_sess and not is_overlay:
            continue
        if (cand_ws is not None or src_ws is not None) and pane_host != cand_host:
            continue
        row = dict(entry)
        if e_ow == src_ow and e_sn == src_key:
            row['same_session'] = True
            if e_tid is not None and int(e_tid) in cur_sess_pos_by_tid:
                row['tab_pos'] = cur_sess_pos_by_tid[int(e_tid)]
            cur_sess_tabs.append(row)
        elif e_ow == src_ow:
            same_win_other_tabs.append(row)
        else:
            other_win_tabs.append(row)

    eligible = cur_sess_tabs + same_win_other_tabs + other_win_tabs
    if not eligible:
        common.notify(boss, target_window_id, 'Move Pane', f'No other {src_host} tabs available to join')
        return
    for seq, row in enumerate(eligible, start=1):
        row['seq'] = seq

    cfg_dir = ''
    with suppress(Exception):
        from kitty.constants import config_dir
        cfg_dir = config_dir
    clean_lbl = (src_label or (getattr(window, 'title', '') or '').strip() or 'pane').replace('\n', ' ')[:32]
    panel_proto.open_sp_panel(
        boss,
        ref_win,
        panel_mode='join_pane',
        tabs_snapshot=eligible,
        join_src_wid=int(window.id),
        join_src_label=clean_lbl,
        config_dir=cfg_dir,
    )


_MOVE_NEXT_TO_DIRS: dict[str, tuple[bool, bool, str, str]] = {
    'left': (True, False, '←', 'left of'),
    'right': (True, True, '→', 'right of'),
    'up': (False, False, '↑', 'above'),
    'top': (False, False, '↑', 'above'),
    'down': (False, True, '↓', 'below'),
    'bottom': (False, True, '↓', 'below'),
}


def _collect_move_target_windows(
    tab: Any,
    src_window: Any,
    *,
    only_visible: bool = False,
) -> tuple[bool, list[Any]]:
    """Return ``(src_is_docked, target_windows)`` for in-tab pane relocation."""
    windows = getattr(tab, 'windows', None)
    if windows is None:
        return False, []
    group_for = getattr(windows, 'group_for_window', None)
    src_wg = group_for(src_window) if callable(group_for) else None
    if src_wg is not None and getattr(src_wg, 'dock', None) is not None:
        return True, []
    src_gid = getattr(src_wg, 'id', None)
    src_wid = getattr(src_window, 'id', None)

    if hasattr(windows, 'iter_windows_with_number'):
        raw_wins = [w for _, w in windows.iter_windows_with_number(only_visible=only_visible)]
    else:
        raw_wins = list(windows)

    targets: list[Any] = []
    seen_ids: set[int] = set()
    for w in raw_wins:
        if w is None or w is src_window or getattr(w, 'destroyed', False):
            continue
        wid = getattr(w, 'id', None)
        if src_wid is not None and wid == src_wid:
            continue
        if wid is not None:
            if wid in seen_ids:
                continue
            seen_ids.add(wid)
        if callable(group_for):
            wg = group_for(w)
            if wg is None or getattr(wg, 'dock', None) is not None:
                continue
            if src_gid is not None and getattr(wg, 'id', None) == src_gid:
                continue
        targets.append(w)
    return False, targets


def _move_window_next_to(
    tab: Any,
    src_window: Any,
    dst_window: Any,
    *,
    horizontal: bool,
    after: bool,
    boss: Any = None,
) -> bool:
    """Move ``src_window`` directly beside ``dst_window`` in ``tab``'s splits layout."""
    if tab is None or src_window is None or dst_window is None or src_window is dst_window:
        return False
    if getattr(src_window, 'destroyed', False) or getattr(dst_window, 'destroyed', False):
        return False
    src_wid = getattr(src_window, 'id', None)
    dst_wid = getattr(dst_window, 'id', None)
    if src_wid is not None and src_wid == dst_wid:
        return False
    windows = getattr(tab, 'windows', None)
    if windows is None:
        return False
    group_for = getattr(windows, 'group_for_window', None)
    src_wg = group_for(src_window) if callable(group_for) else None
    dst_wg = group_for(dst_window) if callable(group_for) else None
    if callable(group_for):
        if (
            src_wg is None
            or dst_wg is None
            or getattr(src_wg, 'id', None) == getattr(dst_wg, 'id', None)
            or getattr(src_wg, 'dock', None) is not None
            or getattr(dst_wg, 'dock', None) is not None
        ):
            return False

    suppress_ctx = (
        boss.suppress_focus_change_events()
        if boss is not None and hasattr(boss, 'suppress_focus_change_events')
        else nullcontext()
    )
    with suppress_ctx:
        if getattr(getattr(tab, 'current_layout', None), 'name', None) != 'splits':
            tab.goto_layout('splits')
        layout = getattr(tab, 'current_layout', None)
        if layout is None:
            return False
        if hasattr(layout, 'insert_window_next_to'):
            layout.insert_window_next_to(windows, src_window, dst_window, horizontal, after)
        elif (
            src_wg is not None
            and dst_wg is not None
            and hasattr(layout, 'remove_windows')
            and hasattr(layout, 'pairs_root')
        ):
            layout.remove_windows(src_wg.id)
            pair = layout.pairs_root.pair_for_window(dst_wg.id)
            if pair is not None and hasattr(layout, 'split_and_add_window'):
                layout.split_and_add_window(pair, dst_wg.id, src_wg.id, horizontal, after)
            elif pair is not None and hasattr(pair, 'split_and_add'):
                pair.split_and_add(dst_wg.id, src_wg.id, horizontal, after)
            elif hasattr(layout, 'balanced_add_window'):
                layout.balanced_add_window(src_wg.id)
            else:
                return False
        else:
            return False
        if hasattr(tab, 'relayout'):
            tab.relayout()
        if hasattr(tab, 'set_active_window'):
            with suppress(Exception):
                tab.set_active_window(src_window)
    return True


def handle_pane_geometry(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    action = args[1]
    if action == 'move_pane_next_to':
        mappings = getattr(boss, 'mappings', None)
        if mappings is not None and hasattr(mappings, 'pop_keyboard_mode_if_is'):
            with suppress(Exception):
                mappings.pop_keyboard_mode_if_is('move_pane')
    if window is None:
        return
    eff_tab = (window.tabref() if hasattr(window, 'tabref') else None) or tab
    if eff_tab is None:
        return
    if registry.is_overlay_window(window, eff_tab):
        _handle_overlay_pane_geometry(action, args, target_window_id, boss, window, eff_tab)
        return
    tab = eff_tab
    os_wid_cur = shpool_state.os_window_id_for_window(window) or getattr(boss.active_tab_manager, 'os_window_id', None)
    tm_cur = boss.os_window_map.get(os_wid_cur) if os_wid_cur is not None else None
    if tm_cur is None:
        return
    sname = shpool_state.window_session_name(window)
    ws_meta = shpool_state.get_workspace_for_window(window)

    def _schedule_ws_save() -> None:
        if ws_meta and os_wid_cur is not None:
            ws_sync.schedule_save(boss, os_wid_cur, session_name=sname or None)

    if action == 'move_pane_next_to':
        raw_dir = (args[2] if len(args) > 2 else '').strip().lower()
        spec = _MOVE_NEXT_TO_DIRS.get(raw_dir)
        if spec is None:
            return
        horizontal, after, arrow, phrase = spec
        src_is_docked, targets = _collect_move_target_windows(tab, window, only_visible=False)
        if src_is_docked:
            common.notify(boss, target_window_id, 'Move Pane', 'Cannot move a docked pane')
            return
        if not targets:
            common.notify(boss, target_window_id, 'Move Pane', 'Only 1 pane in current tab')
            return

        explicit_dst = (args[3] if len(args) > 3 else '').strip()
        if explicit_dst.isdigit():
            want_wid = int(explicit_dst)
            dst_match = next((w for w in targets if getattr(w, 'id', None) == want_wid), None)
            if dst_match is None:
                common.notify(boss, target_window_id, 'Move Pane', f'Target pane {want_wid} not found in current tab')
                return
            if _move_window_next_to(tab, window, dst_match, horizontal=horizontal, after=after, boss=boss):
                _schedule_ws_save()
            return

        # 2-pane fast path: move immediately without flashing a single-choice picker (or ringing bell).
        if len(targets) == 1:
            if _move_window_next_to(tab, window, targets[0], horizontal=horizontal, after=after, boss=boss):
                _schedule_ws_save()
            return

        prev_layout_name = str(getattr(getattr(tab, 'current_layout', None), 'name', '') or '')
        switched_layout = False
        if prev_layout_name != 'splits':
            with suppress(Exception):
                tab.goto_layout('splits')
                switched_layout = True

        _, vis_targets = _collect_move_target_windows(tab, window, only_visible=True)
        effective_targets = vis_targets or targets
        if len(effective_targets) == 1:
            if _move_window_next_to(tab, window, effective_targets[0], horizontal=horizontal, after=after, boss=boss):
                _schedule_ws_save()
            return
        target_ids = {getattr(w, 'id', None) for w in effective_targets if getattr(w, 'id', None) is not None}
        if len(target_ids) < 2 or not hasattr(boss, 'visual_window_select_action'):
            if switched_layout and prev_layout_name:
                with suppress(Exception):
                    tab.goto_layout(prev_layout_name)
            return

        src_wid = getattr(window, 'id', None)
        vs_token = shpool_state.set_visual_select_label(os_wid_cur, f'move {arrow} pick')

        def _on_pick(chosen_tab: Any, chosen_win: Any) -> None:
            shpool_state.clear_visual_select_label(os_wid_cur, vs_token)
            if chosen_win is None or chosen_tab is None or chosen_tab is not tab:
                if switched_layout and prev_layout_name:
                    with suppress(Exception):
                        tab.goto_layout(prev_layout_name)
                return
            win_map = getattr(boss, 'window_id_map', None)
            src_live = win_map.get(src_wid) if isinstance(win_map, dict) and src_wid is not None else window
            if src_live is None or getattr(src_live, 'destroyed', False):
                return
            if _move_window_next_to(
                tab,
                src_live,
                chosen_win,
                horizontal=horizontal,
                after=after,
                boss=boss,
            ):
                _schedule_ws_save()

        try:
            boss.visual_window_select_action(
                tab,
                _on_pick,
                f'Move pane {phrase} target (1-9, click, or Esc)',
                only_window_ids=target_ids,
            )
        except Exception:
            shpool_state.clear_visual_select_label(os_wid_cur, vs_token)
            if switched_layout and prev_layout_name:
                with suppress(Exception):
                    tab.goto_layout(prev_layout_name)
        return

    if action == 'move_pane_edge':
        live_wins = [w for w in getattr(tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
        if len(live_wins) <= 1:
            common.notify(boss, target_window_id, 'Move Pane', 'Only 1 pane in current tab')
            return
        raw_dir = (args[2] if len(args) > 2 else '').strip().lower()
        edge = {'left': 'left', 'right': 'right', 'up': 'top', 'top': 'top', 'down': 'bottom', 'bottom': 'bottom'}.get(raw_dir)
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
            common.notify(boss, target_window_id, 'Break Pane', 'Pane is already alone in its tab')
            return
        if ws_meta and os_wid_cur is not None:
            shpool_state.set_os_window_detaching(os_wid_cur, True, session_name=sname or None)
        try:
            boss._move_window_to(window=window, target_tab_id='new', target_os_window_id=os_wid_cur, new_tab_location='neighbor')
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

    # join_pane <prev|next|1..9>
    direction = (args[2] if len(args) > 2 else 'prev').strip().lower()
    ws_set_j = _os_win_ws_set(os_wid_cur)
    cur_tab_key = registry.canonical_session_key(shpool_state.tab_session_name(tab), ws_set_j)
    all_vis = list(getattr(tm_cur, 'tabs_to_be_shown_in_tab_bar', ()) or getattr(tm_cur, 'tabs', ()))
    visible_tabs = [t for t in all_vis if registry.canonical_session_key(shpool_state.tab_session_name(t), ws_set_j) == cur_tab_key]
    if len(visible_tabs) <= 1:
        common.notify(boss, target_window_id, 'Join Pane', 'Only 1 tab in current session')
        return
    if direction.isdigit():
        want_num = int(direction)
        if want_num < 1 or want_num > len(visible_tabs):
            common.notify(boss, target_window_id, 'Join Pane', f'No tab {want_num} in current session (only {len(visible_tabs)})')
            return
        target_tab = visible_tabs[want_num - 1]
        if target_tab is tab:
            common.notify(boss, target_window_id, 'Join Pane', f'Pane is already in tab {want_num}')
            return
    else:
        delta = 1 if direction in ('next', 'right', '+1', '>', '.') else -1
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


HANDLERS: dict[str, Any] = {
    'move_tab_to_session': handle_move_tab_to_session,
    'move_workspace_os_window': handle_move_workspace_os_window,
    'move_pane_edge': handle_pane_geometry,
    'move_pane_next_to': handle_pane_geometry,
    'break_pane': handle_pane_geometry,
    'join_pane': handle_pane_geometry,
    'join_pane_pick': handle_join_pane_pick,
    'join_pane_to_tab': handle_join_pane_to_tab,
    'toggle_overlay_float': handle_toggle_overlay_float,
}
