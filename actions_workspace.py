"""Workspace lifecycle, tab/pane launch, and close kitten actions (S-1)."""

from __future__ import annotations

from contextlib import suppress
import os
import re
from typing import Any

from . import actions_common as common
from . import config as mux_config
from . import mainthread
from . import mux as shpool_mux
from . import plugins as mux_plugins
from . import registry
from . import state as shpool_state
from . import telemetry

_PREFILL_POLL_INTERVAL_SECONDS = 0.05
_PREFILL_MAX_ATTEMPTS = 300  # 15s max wait for slow SSH / remote rc startup
_PREFILL_FALLBACK_START_ATTEMPTS = 30  # 1.5s warm-up before screen-quiescence fallback
_PREFILL_FALLBACK_STABLE_TICKS = 12  # 0.6s unchanged screen text
_PREFILL_BANNER_MARKERS: tuple[str, ...] = (
    'Reconnecting',
    'Waiting for shared SSH ControlMaster',
    'Connecting to',
    'Disconnected',
    'Session detached',
)


def handle_attach_workspace(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    if len(args) < 4:
        return
    ws_host, ws_id = args[2], args[3]
    target_wid = common.resolve_target_os_wid(boss, window, args[4] if len(args) > 4 else 'current')
    focus_idx_at: int | None = int(args[5].strip()) if (len(args) > 5 and args[5].strip().isdigit()) else None
    found = shpool_state.find_workspace(ws_host, ws_id)
    if found is not None and found[0] in boss.os_window_map:
        existing_wid, existing_sname = found
        existing_meta = shpool_state.get_os_window_workspace(existing_wid, existing_sname)
        if existing_meta and existing_meta.get('detached'):
            def _do_reattach(ok_prep: bool) -> None:
                if not ok_prep:
                    return
                still_meta = shpool_state.get_os_window_workspace(existing_wid, existing_sname)
                if not still_meta or not still_meta.get('detached') or existing_wid not in boss.os_window_map:
                    return
                if not registry.mark_attaching(ws_host, ws_id):
                    return
                cid, ohost = shpool_mux.get_client_identity()

                def _on_reattach(res: Any, err: BaseException | None) -> None:
                    registry.clear_attaching(ws_host, ws_id)
                    cur_meta = shpool_state.get_os_window_workspace(existing_wid, existing_sname)
                    if not cur_meta or not cur_meta.get('detached') or existing_wid not in boss.os_window_map:
                        return
                    ws_d, claim_err = (res if (err is None and isinstance(res, tuple)) else (None, str(err)))
                    if ws_d is not None:
                        ok = shpool_mux.rebuild_workspace_in_os_window(
                            boss, existing_wid, ws_host, ws_d, shpool_state,
                            client_id=cid, owner_host=ohost, focus_tab_idx=focus_idx_at,
                        )
                        if not ok:
                            common.notify(boss, target_window_id, f'Attach failed ({ws_host})', 'Invalid workspace manifest or session build failed')
                        elif isinstance(ws_d.get('_missing_cwds'), list) and ws_d['_missing_cwds']:
                            missing = ws_d['_missing_cwds']
                            disp = mux_config.display_host_alias(ws_host)
                            scope = 'local' if shpool_mux.is_local_host(ws_host) else 'remote'
                            common.notify(
                                boss,
                                target_window_id,
                                f'Resurrect warning ({disp})',
                                f'{len(missing)} saved dir(s) unavailable (e.g. {missing[0]}) — started in $HOME; check {scope} auth/mounts',
                            )
                    elif claim_err:
                        common.notify(boss, target_window_id, f'Attach failed ({ws_host})', str(claim_err))

                mainthread.run_async(
                    lambda: shpool_mux.claim_workspace(ws_host, ws_id, client_id=cid, owner_host=ohost),
                    _on_reattach,
                    name=f'kitty-mux-attach-{ws_id}',
                )

            mux_plugins.prepare_host_before_resurrect(boss, ws_host, _do_reattach)
        else:
            shpool_mux.switch_to_workspace_session(boss, existing_wid, existing_sname, focus_tab_idx=focus_idx_at)
        return

    def _do_attach(ok_prep: bool) -> None:
        if not ok_prep:
            return
        already_now = shpool_state.find_workspace(ws_host, ws_id)
        if already_now is not None and already_now[0] in boss.os_window_map:
            shpool_mux.switch_to_workspace_session(boss, already_now[0], already_now[1], focus_tab_idx=focus_idx_at)
            return
        if not registry.mark_attaching(ws_host, ws_id):
            return
        cid, ohost = shpool_mux.get_client_identity()

        def _on_attach(res: Any, err: BaseException | None) -> None:
            registry.clear_attaching(ws_host, ws_id)
            ws_d, claim_err = (res if (err is None and isinstance(res, tuple)) else (None, str(err)))
            if ws_d is not None:
                already = shpool_state.find_workspace(ws_host, ws_id)
                if already is not None and already[0] in boss.os_window_map:
                    shpool_mux.switch_to_workspace_session(boss, already[0], already[1], focus_tab_idx=focus_idx_at)
                    return
                from . import ws_sync
                live_ow = registry.find_live_workspace_pane_os_wid(
                    boss, ws_host, sessions=ws_sync.manifest_sessions(ws_d)
                )
                if live_ow is not None and live_ow in boss.os_window_map:
                    shpool_mux.switch_to_workspace_session(
                        boss,
                        live_ow,
                        shpool_state.make_kitty_session_name(ws_host, ws_id),
                        focus_tab_idx=focus_idx_at,
                    )
                    return
                if target_wid is not None and target_wid in boss.os_window_map:
                    ok = shpool_mux.open_workspace_in_os_window(
                        boss, target_wid, ws_host, ws_d, shpool_state,
                        client_id=cid, owner_host=ohost, focus_tab_idx=focus_idx_at,
                    )
                else:
                    ok = shpool_mux.open_workspace_in_new_os_window(
                        boss, ws_host, ws_d, shpool_state,
                        client_id=cid, owner_host=ohost, focus_tab_idx=focus_idx_at,
                    ) is not None
                if not ok:
                    reason = (
                        'Workspace is already open in another window'
                        if shpool_state.find_workspace(ws_host, ws_id) is not None
                        else 'Failed to open workspace session'
                    )
                    common.notify(boss, target_window_id, f'Attach failed ({ws_host})', reason)
                elif isinstance(ws_d.get('_missing_cwds'), list) and ws_d['_missing_cwds']:
                    missing = ws_d['_missing_cwds']
                    disp = mux_config.display_host_alias(ws_host)
                    scope = 'local' if shpool_mux.is_local_host(ws_host) else 'remote'
                    common.notify(
                        boss,
                        target_window_id,
                        f'Resurrect warning ({disp})',
                        f'{len(missing)} saved dir(s) unavailable (e.g. {missing[0]}) — started in $HOME; check {scope} auth/mounts',
                    )
            elif claim_err:
                common.notify(boss, target_window_id, f'Attach failed ({ws_host})', str(claim_err))

        mainthread.run_async(
            lambda: shpool_mux.claim_workspace(ws_host, ws_id, client_id=cid, owner_host=ohost),
            _on_attach,
            name=f'kitty-mux-attach-{ws_id}',
        )

    mux_plugins.prepare_host_before_resurrect(boss, ws_host, _do_attach)


def handle_new_workspace(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    if len(args) < 3:
        return
    ws_host = args[2]
    ws_name = args[3] if len(args) > 3 and args[3].strip() else 'main'
    init_cwd = args[4] if len(args) > 4 else ''
    target_wid = common.resolve_target_os_wid(boss, window, args[5] if len(args) > 5 else 'current')

    def _do_new(ok_prep: bool) -> None:
        if not ok_prep:
            return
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
                    common.notify(boss, target_window_id, f'Create workspace failed ({ws_host})', 'Failed to open workspace session')
            elif create_err:
                common.notify(boss, target_window_id, f'Create workspace failed ({ws_host})', str(create_err))

        mainthread.run_async(
            lambda: shpool_mux.create_workspace(ws_host, ws_name, client_id=cid, owner_host=ohost, initial_cwd=init_cwd),
            _on_new,
            name=f'kitty-mux-new-{ws_host}',
        )

    mux_plugins.prepare_host_before_resurrect(boss, ws_host, _do_new)


def handle_prepare_host(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    """Invoke plugin auth/prep hook for `host` if registered, then wake panes / resume reattach."""
    if len(args) < 3:
        return
    ws_host = (args[2] or '').strip()
    reopen_panel = len(args) > 3 and str(args[3]).strip() == '1'
    if not ws_host:
        return
    if shpool_mux.is_local_host(ws_host):
        ws_host = shpool_mux.LOCAL_HOST_ALIAS

    def _on_ready(ok_prep: bool) -> None:
        if not ok_prep:
            return
        if not shpool_mux.is_local_host(ws_host):
            with suppress(Exception):
                mux_plugins.wake_host_panes(boss, ws_host)
        resumed = 0
        with suppress(Exception):
            from . import ws_sync
            resumed = ws_sync.resume_host_auto_reattach(boss, ws_host)
        if reopen_panel and resumed == 0:
            with suppress(Exception):
                from . import actions_admin
                from . import panel_proto
                panel_proto.open_sp_panel(
                    boss,
                    boss.active_window,
                    panel_mode='tree',
                    pick_host=ws_host,
                    config_dir=actions_admin._kitty_config_dir(),
                )

    mux_plugins.prepare_host_before_resurrect(boss, ws_host, _on_ready, only_if_handled=True)


def handle_new_local_tab(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    ctx = shpool_state.detect_remote_context(window)
    if ctx['host']:
        boss.launch('--type=tab', '--cwd', os.path.expanduser('~'))
    else:
        boss.launch('--type=tab', '--cwd=current')


def handle_detach_session(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    if len(args) < 4:
        return
    raw_wid, sname = args[2], args[3]
    if raw_wid.isdigit():
        shpool_mux.detach_workspace_session(boss, int(raw_wid), sname, shpool_state)


def handle_detach_workspace(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    os_wid_cur = shpool_state.os_window_id_for_window(window) or getattr(boss.active_tab_manager, 'os_window_id', None)
    ws_meta = shpool_state.get_workspace_for_window(window) or shpool_state.get_active_workspace_for_os_window(boss, os_wid_cur)
    if not (ws_meta and os_wid_cur is not None):
        common.notify(boss, target_window_id, 'Detach Workspace', 'Active tab is not a workspace')
        return
    sname = ws_meta.get('session_name') or shpool_state.make_kitty_session_name(ws_meta['host'], ws_meta['ws_id'])
    host_disp = mux_config.display_host_alias(ws_meta['host'])
    ws_label = ws_meta.get('ws_name') or ws_meta.get('ws_id') or sname
    boss.confirm(
        f"Detach workspace '{host_disp}:{ws_label}'? (Remote shells keep running)",
        lambda confirmed: shpool_mux.detach_workspace_session(boss, os_wid_cur, sname, shpool_state) if confirmed else None,
        window=window,
        title='Detach Workspace',
    )


def _close_windows_now(boss: Any, wins: list[Any]) -> None:
    if not wins:
        return
    with suppress(Exception):
        if hasattr(boss, 'close_windows_no_confirm'):
            boss.close_windows_no_confirm(wins)
        elif hasattr(boss, 'mark_window_for_close'):
            for w in wins:
                boss.mark_window_for_close(w)
        else:
            for w in wins:
                boss.close_window_no_confirm(w)


def handle_close_tab(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    cur_tab = (window.tabref() if (window is not None and hasattr(window, 'tabref')) else None) or tab
    if cur_tab is None:
        return
    live_ws = [w for w in getattr(cur_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
    if not live_ws:
        return
    first_ws_meta = shpool_state.get_workspace_for_window(live_ws[0])
    if (first_ws_meta and first_ws_meta.get('detached')) or all(registry.is_placeholder_window(w) for w in live_ws):
        _close_windows_now(boss, live_ws)
        return

    os_wid_cur = shpool_state.os_window_id_for_window(live_ws[0]) or getattr(boss.active_tab_manager, 'os_window_id', None)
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
        ws_tabs_count = sum(
            1
            for t_cand in (getattr(tm_cur, 'tabs', ()) if tm_cur is not None else ())
            if any(not getattr(w, 'destroyed', False) and shpool_state.window_session_name(w) == sname for w in getattr(t_cand, 'windows', ()))
        )
        ws_label = ws_meta.get('ws_name') or ws_meta['ws_id']
        host_disp = mux_config.display_host_alias(ws_meta['host'])
        msg = (
            f"{pin_prefix}Close final tab ({pane_count} {pane_word}) and DELETE workspace '{ws_label}' on {host_disp}?"
            if ws_tabs_count <= 1
            else f"{pin_prefix}Close tab ({pane_count} {pane_word}) and kill remote shell(s) in '{ws_label}' ({host_disp})?"
        )
        confirm_title = 'Close Pinned Tab' if pin_icon else 'Close Workspace Tab'
    else:
        t_label = (getattr(cur_tab, 'name', '') or getattr(cur_tab, 'title', '') or 'tab').strip()
        msg = f"{pin_prefix}Close tab '{t_label}' ({pane_count} {pane_word})?"
        confirm_title = 'Close Pinned Tab' if pin_icon else 'Close Tab'

    def _on_confirm_tab(confirmed: bool) -> None:
        if not confirmed:
            return
        if not ws_meta or not remote_by_host:
            _close_windows_now(boss, [boss.window_id_map[wid] for wid in win_ids if wid in boss.window_id_map])
            return
        ws_id_k, ws_cid_k = ws_meta['ws_id'], ws_meta['client_id']

        def _kill_worker() -> list[str]:
            errs: list[str] = []
            for h, sess_list in remote_by_host.items():
                ok, _data, err = shpool_mux.kill_workspace_panes(h, ws_id_k, sess_list, ws_cid_k)
                if not ok and err:
                    errs.append(f'{h}: {err}')
            return errs

        def _on_kill_done(errs: Any, exc: BaseException | None) -> None:
            _close_windows_now(boss, [boss.window_id_map[wid] for wid in win_ids if wid in boss.window_id_map])
            err_list = list(errs or ())
            if exc is not None:
                err_list.append(str(exc))
            if err_list:
                common.notify(boss, target_window_id, 'Close tab warning', '; '.join(err_list))

        mainthread.run_async(_kill_worker, _on_kill_done, name='kitty-mux-kill-tab')

    boss.confirm(msg, _on_confirm_tab, window=window, title=confirm_title)


def handle_close_pane(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    if window is None:
        return
    os_wid_cur = shpool_state.os_window_id_for_window(window) or getattr(boss.active_tab_manager, 'os_window_id', None)
    ws_meta = shpool_state.get_workspace_for_window(window)
    uv = getattr(window, 'user_vars', None) or {}
    if registry.is_placeholder_window(window) or (ws_meta and ws_meta.get('detached')):
        _close_windows_now(boss, [window])
        return
    pin_icon = (uv.get('pin_icon') or '').strip()

    def _confirm_pinned_or_default() -> None:
        if pin_icon:
            wid_p = window.id
            boss.confirm(
                f'Close pinned tab ({pin_icon})?',
                lambda ok: _close_windows_now(boss, [boss.window_id_map[wid_p]]) if (ok and wid_p in boss.window_id_map) else None,
                window=window,
                title='Close Pinned Tab',
            )
            return
        if registry.is_overlay_window(window, tab):
            wid_o = window.id
            boss.confirm(
                'Close overlay?',
                lambda ok: _close_windows_now(boss, [boss.window_id_map[wid_o]]) if (ok and wid_o in boss.window_id_map) else None,
                window=window,
                title='Close Overlay',
            )
            return
        boss.close_window_with_confirmation()

    is_overlay_panel = registry.is_overlay_panel_window(window)
    if is_overlay_panel and not ws_meta:
        caller_ctx = registry.find_overlay_caller(boss, window, tab)
        if caller_ctx is not None:
            ws_meta = shpool_state.get_workspace_for_window(caller_ctx[2])

    if not ws_meta:
        _confirm_pinned_or_default()
        return

    sname = ws_meta.get('session_name') or shpool_state.make_kitty_session_name(ws_meta['host'], ws_meta['ws_id'])
    w_ctx = shpool_state.detect_remote_context(window)
    p_host = (ws_meta.get('host') or w_ctx.get('host') or '').strip()
    p_sess = (w_ctx.get('session') or '').strip()
    if not p_host or not p_sess:
        _confirm_pinned_or_default()
        return

    is_overlay = is_overlay_panel or registry.is_in_pane_overlay_window(tab, window)
    if is_overlay:
        total_panes = 2
    else:
        tm_cur = boss.os_window_map.get(os_wid_cur) if os_wid_cur is not None else None
        total_panes = sum(
            1
            for t in (getattr(tm_cur, 'tabs', ()) if tm_cur is not None else ())
            for w in getattr(t, 'windows', ())
            if not getattr(w, 'destroyed', False) and shpool_state.window_session_name(w) == sname
        )
    ws_label = ws_meta.get('ws_name') or ws_meta['ws_id']
    pin_prefix = f'PINNED ({pin_icon}) — ' if pin_icon else ''
    if is_overlay:
        msg = f"Close overlay and kill remote process in workspace '{ws_label}' ({p_host})?"
        confirm_title = 'Close Overlay'
    else:
        msg = (
            f"{pin_prefix}Close final pane and DELETE workspace '{ws_label}' on {p_host}?"
            if total_panes <= 1
            else f"{pin_prefix}Close pane and kill remote shell in workspace '{ws_label}' ({p_host})?"
        )
        confirm_title = 'Close Pinned Tab' if pin_icon else 'Close Workspace Pane'
    win_id = window.id

    def _on_confirm_pane(confirmed: bool) -> None:
        if not confirmed:
            return
        ws_id_kp, ws_cid_kp = ws_meta['ws_id'], ws_meta['client_id']

        def _on_kill_pane_done(res: Any, exc: BaseException | None) -> None:
            w_target = boss.window_id_map.get(win_id)
            if w_target is not None:
                _close_windows_now(boss, [w_target])
            err_msg = str(exc) if exc is not None else (str(res[2]) if (isinstance(res, tuple) and not res[0] and len(res) > 2 and res[2]) else '')
            if err_msg:
                common.notify(boss, target_window_id, f'Kill pane warning ({p_host})', err_msg)

        mainthread.run_async(
            lambda: shpool_mux.kill_workspace_panes(p_host, ws_id_kp, [p_sess], ws_cid_kp),
            _on_kill_pane_done,
            name=f'kitty-mux-kill-pane-{p_host}',
        )

    boss.confirm(msg, _on_confirm_pane, window=window, title=confirm_title)


def format_prefill_payload(text: str, *, bracketed_paste: bool) -> str:
    """Format sanitized text for safe prompt prefill without pressing Enter.

    Single-line text is returned verbatim. Multi-line text is wrapped in bracketed
    paste sequences when the target shell supports it so all lines remain editable
    at the prompt without executing any line; otherwise lines are collapsed into a
    single space-separated line (stripping trailing ``\\`` continuations) so no
    line can auto-execute.
    """
    if not isinstance(text, str) or not text:
        return ''
    normalized = text.replace('\r\n', '\n').replace('\r', '\n')
    cleaned = ''.join(
        ch for ch in normalized
        if ch in ('\n', '\t') or not (
            ord(ch) < 0x20
            or (0x7F <= ord(ch) <= 0x9F)
            or (0xD800 <= ord(ch) <= 0xDFFF)
            or ch in ('\u2028', '\u2029')
        )
    ).rstrip('\n')
    if not cleaned.strip():
        return ''
    if '\n' not in cleaned:
        return cleaned
    if bracketed_paste:
        return f'\x1b[200~{cleaned}\x1b[201~'
    parts: list[str] = []
    for raw_ln in cleaned.split('\n'):
        ln = re.sub(r'[ \t]*\\$', '', raw_ln).strip()
        if ln:
            parts.append(ln)
    return ' '.join(parts)


def _is_managed_wrapper_window(window: Any) -> bool:
    uv = getattr(window, 'user_vars', None) or {}
    if (uv.get('shpool_host') or '').strip():
        return True
    wid = getattr(window, 'id', None)
    if wid is not None and registry.get_pane(wid) is not None:
        return True
    cmdline = list(getattr(getattr(window, 'child', None), 'cmdline', ()) or ())
    return any(os.path.basename(str(tok)) in ('ssh.py', 'mux_attach.py') for tok in cmdline)


def _is_local_shell_at_prompt(window: Any) -> bool:
    try:
        from . import session_prefill as mux_session_prefill
        return bool(mux_session_prefill._is_shell_at_prompt(window))
    except Exception:
        return False


def schedule_prompt_prefill(boss: Any, window_id: int, text: str) -> None:
    """Wait until ``window_id`` reaches an interactive shell prompt, then prefill ``text``."""
    if not text or not text.strip():
        return
    try:
        from kitty.fast_data_types import add_timer, remove_timer
    except ImportError:
        win = (getattr(boss, 'window_id_map', None) or {}).get(window_id)
        if win is not None:
            bp = bool(getattr(getattr(win, 'screen', None), 'in_bracketed_paste_mode', False))
            payload = format_prefill_payload(text, bracketed_paste=bp)
            if payload:
                with suppress(Exception):
                    win.write_to_child(payload)
        return

    is_multiline = '\n' in text
    st: dict[str, Any] = {
        'attempts': 0,
        'bp_ticks': 0,
        'prompt_ticks': 0,
        'stable_ticks': 0,
        'last_visible': '',
    }

    def _finish(timer_id: int | None, win: Any | None, *, bracketed: bool) -> None:
        if timer_id is not None:
            with suppress(Exception):
                remove_timer(timer_id)
        if win is None or getattr(win, 'destroyed', False) or getattr(win, 'child_died', False):
            return
        payload = format_prefill_payload(text, bracketed_paste=bracketed)
        if payload:
            with suppress(Exception):
                win.write_to_child(payload)

    def _poll(timer_id: int | None) -> None:
        st['attempts'] += 1
        win = (getattr(boss, 'window_id_map', None) or {}).get(window_id)
        if (
            win is None
            or getattr(win, 'destroyed', False)
            or getattr(win, 'child_died', False)
            or st['attempts'] > _PREFILL_MAX_ATTEMPTS
        ):
            if timer_id is not None:
                with suppress(Exception):
                    remove_timer(timer_id)
            return

        screen = getattr(win, 'screen', None)
        if screen is None or getattr(screen, 'in_alternate_screen', False):
            st['bp_ticks'] = 0
            st['prompt_ticks'] = 0
            st['stable_ticks'] = 0
            st['last_visible'] = ''
            return

        bp = bool(getattr(screen, 'in_bracketed_paste_mode', False))
        if bp:
            st['bp_ticks'] += 1
            if st['bp_ticks'] >= 2:
                _finish(timer_id, win, bracketed=True)
            return
        st['bp_ticks'] = 0

        is_wrapper = _is_managed_wrapper_window(win)
        at_prompt = bool(getattr(win, 'at_prompt', False))
        local_ready = (not is_wrapper) and _is_local_shell_at_prompt(win)
        if at_prompt or local_ready:
            st['prompt_ticks'] += 1
            # For multi-line text, give shells a brief grace window to enable
            # bracketed paste right after OSC 133 / raw-mode initialization.
            needed = 6 if is_multiline else 3
            if st['prompt_ticks'] >= needed:
                _finish(timer_id, win, bracketed=False)
            return
        st['prompt_ticks'] = 0

        # Fallback for remote/wrapper shells lacking both bracketed paste and OSC 133.
        if is_wrapper and st['attempts'] >= _PREFILL_FALLBACK_START_ATTEMPTS:
            visible = ''
            with suppress(Exception):
                visible = (win.as_text(as_ansi=False, add_history=False) or '').strip()
            if visible and not any(m in visible for m in _PREFILL_BANNER_MARKERS):
                if visible == st['last_visible']:
                    st['stable_ticks'] += 1
                else:
                    st['last_visible'] = visible
                    st['stable_ticks'] = 1
                if st['stable_ticks'] >= _PREFILL_FALLBACK_STABLE_TICKS:
                    _finish(timer_id, win, bracketed=False)
            else:
                st['last_visible'] = ''
                st['stable_ticks'] = 0

    add_timer(_poll, _PREFILL_POLL_INTERVAL_SECONDS, True)


def _launch_local_split(boss: Any, axis: str, window: Any, tab: Any) -> Any:
    launch_args = [f'--location={axis}', '--cwd=current', '--add-to-session=.']
    try:
        from kitty.launch import launch as kitty_launch, parse_launch_args
    except ImportError:
        new_win = boss.launch(*launch_args)
    else:
        spec = parse_launch_args(launch_args)
        new_win = kitty_launch(boss, spec.opts, spec.args, target_tab=tab, rc_from_window=window)
    if new_win is None and tab is not None:
        cand = getattr(tab, 'active_window', None)
        if cand is not None and cand is not window:
            new_win = cand
    return new_win


def _launch_split_pane(
    boss: Any,
    window: Any,
    tab: Any,
    *,
    action: str = 'split',
    direction: str = 'down',
) -> Any:
    os_wid_cur = shpool_state.os_window_id_for_window(window) or getattr(boss.active_tab_manager, 'os_window_id', None)
    ws_meta = shpool_state.get_workspace_for_window(window)
    if ws_meta and ws_meta.get('detached'):
        return None
    ws_sname = (
        ws_meta.get('session_name') or shpool_state.make_kitty_session_name(ws_meta['host'], ws_meta['ws_id'])
        if ws_meta
        else None
    )
    ctx = shpool_state.detect_remote_context(window)
    host = (ws_meta['host'] if ws_meta else None) or ctx['host']
    cwd = telemetry.resolve_window_cwd(window, ctx=ctx, host=host)

    direction = (direction or '').lower()
    axis = ('vsplit' if direction in ('left', 'right') else 'hsplit') if action in ('split', 'split_full') else action
    if tab is not None:
        with suppress(Exception):
            tab.goto_layout('splits')

    if not host:
        new_win = _launch_local_split(boss, axis, window, tab)
    elif ws_meta and os_wid_cur is not None:
        seq = shpool_state.allocate_next_pane_seq(os_wid_cur, session_name=ws_sname)
        sess = shpool_mux.make_pty_name(ws_meta['ws_id'], seq)
        new_win = common.launch_remote_shpool(
            boss, ws_meta['host'], sess, cwd, 'window', location=axis,
            ws_id=ws_meta['ws_id'], ws_name=ws_meta.get('ws_name'), client_id=ws_meta.get('client_id'),
        )
    else:
        sess = shpool_state.next_unique_session_name(host, common.collect_open_sessions_for_host(boss, host))
        new_win = common.launch_remote_shpool(boss, host, sess, cwd, 'window', location=axis)

    if tab is not None:
        if action == 'split' and direction in ('left', 'up'):
            with suppress(Exception):
                tab.layout_action('rotate', ('180',))
        elif action == 'split_full' and direction in ('left', 'right', 'up', 'down'):
            edge = {'up': 'top', 'down': 'bottom'}.get(direction, direction)
            with suppress(Exception):
                tab.layout_action('move_to_screen_edge', (edge,))
    return new_win


def _resolve_source_window(boss: Any, source_window_id: int | None) -> Any:
    wmap = getattr(boss, 'window_id_map', None) or {}
    source_win = wmap.get(source_window_id) if source_window_id is not None else None
    if source_win is None or getattr(source_win, 'destroyed', False):
        source_win = getattr(boss, 'active_window', None)
    if source_win is None or getattr(source_win, 'destroyed', False):
        return None
    return source_win


def _launch_local_tab(boss: Any, window: Any, tab: Any) -> Any:
    launch_args = ['--type=tab', '--cwd=current', '--add-to-session=.']
    try:
        from kitty.launch import launch as kitty_launch, parse_launch_args
    except ImportError:
        new_win = boss.launch(*launch_args)
    else:
        spec = parse_launch_args(launch_args)
        new_win = kitty_launch(boss, spec.opts, spec.args, target_tab=tab, rc_from_window=window)
    if new_win is None:
        cand = getattr(boss, 'active_window', None)
        if cand is not None and cand is not window:
            new_win = cand
    return new_win


def _place_launched_new_tab(
    boss: Any,
    caller_tab: Any,
    new_win: Any,
    location: str,
    *,
    os_wid: int | None = None,
    tab_session: str = '',
) -> bool:
    tref = getattr(new_win, 'tabref', None)
    new_tab = tref() if callable(tref) else None
    tm = None
    if caller_tab is not None:
        tmref = getattr(caller_tab, 'tab_manager_ref', None)
        tm = tmref() if callable(tmref) else None
    if tm is None and os_wid is not None:
        tm = (getattr(boss, 'os_window_map', None) or {}).get(os_wid)
    if tm is None:
        tm = getattr(boss, 'active_tab_manager', None)
    if new_tab is None and tm is not None:
        cand_tab = getattr(tm, 'active_tab', None)
        if cand_tab is not None and cand_tab is not caller_tab:
            new_tab = cand_tab
    if tm is None or new_tab is None or new_tab is caller_tab:
        return False
    if tab_session and not getattr(new_tab, 'created_in_session_name', ''):
        with suppress(Exception):
            new_tab.created_in_session_name = tab_session
    moved = False
    with suppress(Exception):
        from . import ctl_server
        moved = ctl_server._place_new_tab(
            tm,
            caller_tab,
            new_tab,
            location,
            os_wid=os_wid,
            tab_session=tab_session,
        )
    if moved:
        with suppress(Exception):
            tm.mark_tab_bar_dirty()
        if os_wid is not None and tab_session:
            with suppress(Exception):
                from . import ws_sync
                ws_sync.schedule_save(boss, int(os_wid), session_name=tab_session)
    return moved


def _launch_new_tab(boss: Any, window: Any, tab: Any, *, location: str = 'after') -> Any:
    tref_src = getattr(window, 'tabref', None)
    caller_tab = (tref_src() if callable(tref_src) else None) or tab
    os_wid_cur = shpool_state.os_window_id_for_window(window) or getattr(boss.active_tab_manager, 'os_window_id', None)
    ws_meta = shpool_state.get_workspace_for_window(window)
    if ws_meta and ws_meta.get('detached'):
        return None
    ws_sname = (
        ws_meta.get('session_name') or shpool_state.make_kitty_session_name(ws_meta['host'], ws_meta['ws_id'])
        if ws_meta
        else None
    )
    ctx = shpool_state.detect_remote_context(window)
    host = (ws_meta['host'] if ws_meta else None) or ctx['host']
    cwd = telemetry.resolve_window_cwd(window, ctx=ctx, host=host)
    if ws_meta and os_wid_cur is not None:
        seq = shpool_state.allocate_next_pane_seq(os_wid_cur, session_name=ws_sname)
        sess = shpool_mux.make_pty_name(ws_meta['ws_id'], seq)
        new_win = common.launch_remote_shpool(
            boss, ws_meta['host'], sess, cwd, 'tab',
            ws_id=ws_meta['ws_id'], ws_name=ws_meta.get('ws_name'), client_id=ws_meta.get('client_id'),
        )
    elif host:
        sess = shpool_state.next_unique_session_name(host, common.collect_open_sessions_for_host(boss, host))
        new_win = common.launch_remote_shpool(boss, host, sess, cwd, 'tab')
    else:
        new_win = _launch_local_tab(boss, window, caller_tab)
    if new_win is None:
        cand = getattr(boss, 'active_window', None)
        if cand is not None and cand is not window:
            new_win = cand
    loc = (location or 'last').strip().lower()
    if new_win is not None and caller_tab is not None and loc != 'last':
        _place_launched_new_tab(boss, caller_tab, new_win, loc, os_wid=os_wid_cur, tab_session=ws_sname or '')
    return new_win


def run_text_in_bottom_split(boss: Any, source_window_id: int | None, text: str) -> Any:
    """Open a pane-local bottom split below ``source_window_id`` and prefill ``text`` without Enter."""
    if not isinstance(text, str) or not text.strip():
        return None
    source_win = _resolve_source_window(boss, source_window_id)
    if source_win is None:
        return None
    tref = getattr(source_win, 'tabref', None)
    tab = (tref() if callable(tref) else None) or getattr(boss, 'active_tab', None)
    if tab is not None and getattr(tab, 'active_window', None) is not source_win:
        with suppress(Exception):
            tab.set_active_window(source_win)
    new_win = _launch_split_pane(boss, source_win, tab, action='split', direction='down')
    if new_win is not None:
        if tab is not None:
            with suppress(Exception):
                tab.set_active_window(new_win)
        new_wid = getattr(new_win, 'id', None)
        if new_wid is not None:
            schedule_prompt_prefill(boss, int(new_wid), text)
    return new_win


def run_text_in_new_tab(boss: Any, source_window_id: int | None, text: str) -> Any:
    """Open a new tab on the same host/workspace/CWD as ``source_window_id`` and prefill ``text`` without Enter."""
    if not isinstance(text, str) or not text.strip():
        return None
    source_win = _resolve_source_window(boss, source_window_id)
    if source_win is None:
        return None
    tref = getattr(source_win, 'tabref', None)
    tab = (tref() if callable(tref) else None) or getattr(boss, 'active_tab', None)
    if tab is not None and getattr(tab, 'active_window', None) is not source_win:
        with suppress(Exception):
            tab.set_active_window(source_win)
    new_win = _launch_new_tab(boss, source_win, tab)
    if new_win is not None:
        new_wid = getattr(new_win, 'id', None)
        if new_wid is not None:
            schedule_prompt_prefill(boss, int(new_wid), text)
    return new_win


def handle_launch_tab_or_split(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    action = args[1]
    if action == 'new_tab':
        location = (args[2] if len(args) > 2 else 'after').strip().lower() or 'after'
        _launch_new_tab(boss, window, tab, location=location)
        return

    direction = (args[2] if len(args) > 2 else '').lower()
    _launch_split_pane(boss, window, tab, action=action, direction=direction)


HANDLERS: dict[str, Any] = {
    'attach_workspace': handle_attach_workspace,
    'new_workspace': handle_new_workspace,
    'prepare_host': handle_prepare_host,
    'new_local_tab': handle_new_local_tab,
    'detach_session': handle_detach_session,
    'detach_workspace': handle_detach_workspace,
    'close_tab': handle_close_tab,
    'close_pane': handle_close_pane,
    'new_tab': handle_launch_tab_or_split,
    'vsplit': handle_launch_tab_or_split,
    'hsplit': handle_launch_tab_or_split,
    'split': handle_launch_tab_or_split,
    'split_full': handle_launch_tab_or_split,
}
