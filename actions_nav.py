"""Navigation, session-switching, alert-jumping, and tab-finder kitten actions (S-1)."""

from __future__ import annotations

from contextlib import suppress
import os
import re
import sys
from typing import Any

from . import actions_common as common
from . import config as mux_config
from . import ctl_server
from . import mux as shpool_mux
from . import panel_proto
from . import registry
from . import state as shpool_state
from . import telemetry
from . import ws_sync

_BADGE_NUM_RE = re.compile(r'^[1-9][0-9]*$')
_TITLE_BADGE_RE = re.compile(r'(?:·|\()([1-9][0-9]*[a-z]*|0m|now)\)?$')


def handle_nav_or_swap(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    action = args[1]
    raw_dir = args[2] if len(args) > 2 else 'left'
    direction = {'up': 'top', 'down': 'bottom'}.get(raw_dir, raw_dir)
    if tab is None:
        return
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


def _classify_alert_tab(cand_tab: Any) -> tuple[Any, Any]:
    high_w = None
    low_w = None
    t_title = (getattr(cand_tab, 'name', '') or getattr(cand_tab, 'title', '') or '').strip()
    live_ws = [w for w in getattr(cand_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
    if any(((getattr(w, 'user_vars', None) or {}).get('notify_suppress') or '').strip() == '1' for w in live_ws):
        return (None, None)
    for w in live_ws:
        uv = getattr(w, 'user_vars', None) or {}
        nprio = (uv.get('notify_priority') or '').strip().lower()
        if (uv.get('notify_suppress') or '').strip() == '1' or nprio == 'none':
            continue
        st = telemetry.effective_agent_status(w)
        in_grace = telemetry.is_window_in_shpool_attach_grace(w)
        pbadge = (uv.get('pin_badge') or '').strip()
        if not pbadge:
            w_title = (getattr(w, 'title', '') or '').strip() or t_title
            m_tb = _TITLE_BADGE_RE.search(w_title)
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
        if st == 'running' or bool(_BADGE_NUM_RE.match(pbadge)) or bool(tbadge) or nprio == 'low':
            is_low = True

        if is_high and high_w is None:
            high_w = w
        if is_low and low_w is None:
            low_w = w
    return (high_w, low_w)


def handle_next_alert(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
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

    for offset in range(1, n + 1):
        cand = tabs[(cur_idx + offset) % n]
        hw, _lw = _classify_alert_tab(cand)
        if hw is not None:
            _jump_to(cand, hw)
            return
    for offset in range(1, n + 1):
        cand = tabs[(cur_idx + offset) % n]
        _hw, lw = _classify_alert_tab(cand)
        if lw is not None:
            _jump_to(cand, lw)
            return
    common.notify(boss, target_window_id, 'Kitty', 'No active alerts, pending items, or running agents')


def handle_toggle_notify_mode(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    cur_tab = (window.tabref() if (window is not None and hasattr(window, 'tabref')) else None) or tab
    if cur_tab is None:
        return
    live_ws = [w for w in getattr(cur_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
    if not live_ws:
        return
    is_muted = any(((getattr(w, 'user_vars', None) or {}).get('notify_suppress') or '').strip() == '1' for w in live_ws)
    is_always = any(((getattr(w, 'user_vars', None) or {}).get('notify_priority') or '').strip().lower() in ('low', 'high') for w in live_ws)
    next_mode = 'muted' if (not is_muted and not is_always) else ('always' if is_muted else 'regular')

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
    label_map = {'muted': 'Muted (suppressed)', 'always': 'Always alerted (yellow)', 'regular': 'Regular'}
    common.notify(boss, target_window_id, 'Tab Notifications', label_map[next_mode])


def _activate_matched_tab(boss: Any, matched_tm: Any, matched_tab: Any) -> None:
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
    common.focus_os_window_safe(target_ow)
    with suppress(Exception):
        shpool_state.sync_tab_bar_filter(boss)
    with suppress(Exception):
        matched_tm.mark_tab_bar_dirty()


def handle_switch_session(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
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
    cur_tab_t = getattr(tm_t, 'active_tab', None)
    if cur_tab_t is not None:
        cur_sn_t = shpool_state.tab_session_name(cur_tab_t)
        out_key = cur_sn_t if cur_sn_t in ws_snames_t else '__local__'
        if out_key != sname:
            shpool_state.record_session_active_tab(os_wid_t, out_key, getattr(cur_tab_t, 'id', None))

    tab_id_t = int(args[4]) if (len(args) > 4 and args[4].isdigit()) else None
    if sname == '__local__':
        local_tabs_t = [t for t in getattr(tm_t, 'tabs', ()) if shpool_state.tab_session_name(t) not in ws_snames_t]
        chosen_tab = next((t for t in getattr(tm_t, 'tabs', ()) if t.id == tab_id_t), None) if tab_id_t is not None else None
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
        common.focus_os_window_safe(os_wid_t)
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
        ctl_server.sync_servers_for_boss(boss)


def handle_reorder_session(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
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


def handle_set_session_color(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    if len(args) < 4:
        return
    sname, color = args[2].strip(), args[3].strip().lower()
    if sname and color:
        shpool_state.set_session_color(sname, color)
        for tm_c in boss.all_tab_managers:
            with suppress(Exception):
                tm_c.mark_tab_bar_dirty()


def handle_cycle_or_prev_workspace(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    action = args[1]
    os_wid_cur = shpool_state.os_window_id_for_window(window) or getattr(boss.active_tab_manager, 'os_window_id', None)
    if action == 'prev_workspace':
        with suppress(Exception):
            from kitty.session import goto_previous_session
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
    local_tabs = [
        t for t in (getattr(tm_cur, 'tabs', ()) if tm_cur is not None else ())
        if shpool_state.tab_session_name(t) not in ws_snames
    ]
    ordered_names = shpool_state.get_ordered_sessions_in_os_window(boss, os_wid_cur)
    candidates = [(os_wid_cur, sn) for sn in ordered_names if os_wid_cur is not None]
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

    if nxt_ow is None:
        return
    if nxt_sname == '__local__' and local_tabs and tm_cur is not None:
        rem_tid = shpool_state.get_session_active_tab(nxt_ow, '__local__')
        target_local = next((t for t in local_tabs if getattr(t, 'id', None) == rem_tid), None) if rem_tid is not None else None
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
        common.focus_os_window_safe(nxt_ow)
        with suppress(Exception):
            shpool_state.sync_tab_bar_filter(boss)
        with suppress(Exception):
            tm_cur.mark_tab_bar_dirty()
    else:
        shpool_mux.switch_to_workspace_session(boss, nxt_ow, nxt_sname)
        with suppress(Exception):
            shpool_state.sync_tab_bar_filter(boss)


def _build_tabs_snapshot(boss: Any, cur_ow: int | None) -> list[dict[str, Any]]:
    tbmod = sys.modules.get('kitty_mux.tab_bar')
    host_aliases = (mux_config.load_config().get('statusbar') or {}).get('host_aliases') or {}
    if not isinstance(host_aliases, dict):
        host_aliases = {}
    telemetry_by_host: dict[str, dict[str, Any] | None] = {}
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
            if registry.is_aux_window(aw) or not uv_aw.get('shpool_session'):
                for cand_w in live_ws:
                    uv_c = getattr(cand_w, 'user_vars', None) or {}
                    if not registry.is_aux_window(cand_w) and uv_c.get('shpool_session'):
                        aw = cand_w
                        break
            uv = getattr(aw, 'user_vars', None) or {}
            w_ctx = shpool_state.detect_remote_context(aw)
            ws_meta_t = shpool_state.get_workspace_for_window(aw)
            host = (ws_meta_t.get('host') if ws_meta_t else None) or (w_ctx.get('host') or 'local')
            host_disp = str(host_aliases.get(host, host)) if host != 'local' else 'local'
            sess = (w_ctx.get('session') or '').strip()
            raw_sn = shpool_state.tab_session_name(cand_tab) or '__local__'
            t_sn = raw_sn if raw_sn in ws_snames_ow else '__local__'
            ws_name = (
                (ws_meta_t.get('ws_name') or ws_meta_t.get('ws_id'))
                if ws_meta_t
                else ('local' if (host == 'local' or t_sn == '__local__') else t_sn)
            )
            color = shpool_state.get_or_assign_session_color(t_sn) if t_sn != '__local__' else 'teal'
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
            if sess:
                if host not in telemetry_by_host:
                    telemetry_by_host[host] = telemetry.get_host_telemetry(host)
                tmet = telemetry_by_host[host]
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
    return tabs_snapshot


def handle_find_tab(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    cur_ow = shpool_state.os_window_id_for_window(window) or getattr(boss.active_tab_manager, 'os_window_id', None)
    if len(args) > 2 and args[2].strip():
        q = ' '.join(args[2:]).strip()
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
                for nm in (getattr(cand_tab, 'name', '') or '', getattr(cand_tab, 'title', '') or ''):
                    if nm.strip():
                        primary_names.append(nm.strip())
                for w in live_ws:
                    uv = getattr(w, 'user_vars', None) or {}
                    for nm in (uv.get('tab_name') or '', getattr(w, 'title', '') or ''):
                        if nm.strip():
                            primary_names.append(nm.strip())
                    w_ctx = shpool_state.detect_remote_context(w)
                    host = (w_ctx.get('host') or '').strip()
                    sess = (w_ctx.get('session') or '').strip()
                    cwd = ''
                    if host and sess:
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
            common.notify(boss, target_window_id, 'Goto Tab', f'No tab matching: {q}')
            return
        _activate_matched_tab(boss, best_target[0], best_target[1])
        return

    cfg_dir = ''
    with suppress(Exception):
        from kitty.constants import config_dir
        cfg_dir = config_dir
    panel_proto.open_sp_panel(
        boss, window, panel_mode='tabs', tabs_snapshot=_build_tabs_snapshot(boss, cur_ow), config_dir=cfg_dir
    )


def handle_goto_tab(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    if len(args) < 3:
        return
    icon = args[2].strip()
    title_re_raw = args[3].strip() if len(args) > 3 else ''
    label = (args[4].strip() if len(args) > 4 else '') or icon
    title_pat = None
    if title_re_raw:
        with suppress(re.error):
            title_pat = re.compile(title_re_raw, re.IGNORECASE)
    matched_tm = matched_tab = fallback_tm = fallback_tab = None
    for cand_tm in boss.all_tab_managers:
        for cand_tab in getattr(cand_tm, 'tabs', ()):
            live_ws = [w for w in getattr(cand_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
            if icon and any(((getattr(w, 'user_vars', None) or {}).get('pin_icon') or '').strip() == icon for w in live_ws):
                matched_tm, matched_tab = cand_tm, cand_tab
                break
            if fallback_tab is None and title_pat is not None:
                t_names = [(getattr(cand_tab, 'name', '') or '').strip(), (getattr(cand_tab, 'title', '') or '').strip()]
                t_names.extend((getattr(w, 'title', '') or '').strip() for w in live_ws)
                if any(nm and title_pat.search(nm) for nm in t_names):
                    fallback_tm, fallback_tab = cand_tm, cand_tab
        if matched_tab is not None:
            break
    if matched_tab is None:
        matched_tm, matched_tab = fallback_tm, fallback_tab
    if matched_tab is None or matched_tm is None:
        common.notify(boss, target_window_id, 'Goto', f'{label} tab not found')
        return
    _activate_matched_tab(boss, matched_tm, matched_tab)


def handle_pin_tab(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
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


def handle_goto_last_tab(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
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
    vis_tabs = [t for t in all_tabs if (shpool_state.tab_session_name(t) == cur_sn if (cur_sn and cur_sn in ws_snames) else shpool_state.tab_session_name(t) not in ws_snames)]
    target = (vis_tabs or all_tabs)[-1]
    if target is not cur_tab:
        with suppress(Exception):
            tm.set_active_tab(target)
        with suppress(Exception):
            tm.mark_tab_bar_dirty()


HANDLERS: dict[str, Any] = {
    'nav': handle_nav_or_swap,
    'swap_pane': handle_nav_or_swap,
    'next_alert': handle_next_alert,
    'toggle_notify_mode': handle_toggle_notify_mode,
    'switch_session': handle_switch_session,
    'reorder_session': handle_reorder_session,
    'set_session_color': handle_set_session_color,
    'cycle_workspace': handle_cycle_or_prev_workspace,
    'prev_workspace': handle_cycle_or_prev_workspace,
    'find_tab': handle_find_tab,
    'goto_tab': handle_goto_tab,
    'pin_tab': handle_pin_tab,
    'goto_last_tab': handle_goto_last_tab,
}
