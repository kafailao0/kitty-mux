"""Navigation, session-switching, alert-jumping, and tab-finder kitten actions (S-1)."""

from __future__ import annotations

import base64
from contextlib import suppress
import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from typing import Any

from . import actions_common as common
from . import config as mux_config
from . import ctl_server
from . import kmux_ctl
from . import mux as shpool_mux
from . import panel_proto
from . import paths
from . import registry
from . import ssh_util
from . import state as shpool_state
from . import tab_model
from . import telemetry
from . import ws_sync
from . import zmx

_BADGE_NUM_RE = tab_model.BADGE_NUM_RE
_TITLE_BADGE_RE = tab_model.PIN_TITLE_COUNT_RE
_AGENT_STATUS_RANK: dict[str, int] = tab_model.AGENT_STATUS_RANK

_PANE_VAR_PERSIST_LOCK = threading.Lock()
_PANE_VAR_PENDING: dict[tuple[str, str], dict[str, str]] = {}
_PANE_VAR_WORKERS: set[str] = set()
_PANE_VAR_THREADS: dict[str, threading.Thread] = {}

_ALERT_CYCLE_TIMEOUT_SECONDS = 15.0
# window_id -> tier visited in the active `next_alert` cycle ('high' or 'low')
_ALERT_CYCLE_VISITED: dict[int, str] = {}
_ALERT_CYCLE_LAST_WID: int | None = None
_ALERT_CYCLE_LAST_TS: float = 0.0


def reset_alert_cycle_for_tests() -> None:
    """Clear in-memory `next_alert` cycle state (for deterministic unit tests)."""
    global _ALERT_CYCLE_LAST_WID, _ALERT_CYCLE_LAST_TS
    _ALERT_CYCLE_VISITED.clear()
    _ALERT_CYCLE_LAST_WID = None
    _ALERT_CYCLE_LAST_TS = 0.0

_REMOTE_PERSIST_PANE_VARS_SRC = """\
import fcntl, json, os, re, sys
ok = {"pin_icon", "pin_badge", "tab_badge", "notify_priority", "notify_suppress", "notify_always", "tab_name"}
sre = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@:-]{0,127}$")
batch = json.load(sys.stdin)
if not isinstance(batch, dict):
    sys.exit(0)
pdir = os.path.expanduser(
    (os.environ.get("KITTY_MUX_PANE_VARS_DIR") or "").strip()
    or "~/.local/state/kitty-mux/pane-vars"
)
os.makedirs(pdir, mode=0o700, exist_ok=True)
try:
    os.chmod(pdir, 0o700)
except OSError:
    pass
with open(os.path.join(pdir, ".lock"), "a+", encoding="utf-8") as lf:
    fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
    for sess, kv in batch.items():
        if not isinstance(sess, str) or not sess or sess.isdigit() or not sre.match(sess) or not isinstance(kv, dict):
            continue
        tp = os.path.join(pdir, f"{sess}.json")
        cur = {}
        if os.path.isfile(tp):
            try:
                with open(tp, encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    cur = {str(rk): str(rv) for rk, rv in raw.items() if rk in ok and isinstance(rv, str) and rv}
            except Exception:
                cur = {}
        for k, v in kv.items():
            if k not in ok:
                continue
            sv = str(v or "")
            if sv:
                cur[k] = sv
            else:
                cur.pop(k, None)
        if cur:
            tmp = f"{tp}.{os.getpid()}.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as tf:
                    json.dump(cur, tf, separators=(",", ":"))
                os.replace(tmp, tp)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        else:
            try:
                os.unlink(tp)
            except OSError:
                pass
"""
_REMOTE_PERSIST_PANE_VARS_B64 = base64.b64encode(_REMOTE_PERSIST_PANE_VARS_SRC.encode('utf-8')).decode('ascii')


def _pane_host_and_session(w: Any) -> tuple[str, str]:
    ident = registry.resolve_pane_identity(w, register=False) or {}
    host = (ident.get('host') or '').strip()
    sess = (ident.get('session') or '').strip()
    if not sess:
        ctx = shpool_state.detect_remote_context(w)
        if not host:
            host = (ctx.get('host') or '').strip()
        sess = (ctx.get('session') or '').strip()
    if not sess:
        uv = getattr(w, 'user_vars', None) or {}
        sess = (uv.get('shpool_session') or '').strip()
        if not host and sess:
            host = (uv.get('shpool_host') or '').strip() or ssh_util.LOCAL_HOST_ALIAS
    return (host, sess)


def _persist_local_pane_vars(session: str, updates: dict[str, str]) -> None:
    sess = (session or '').strip()
    if not sess or sess.isdigit() or not zmx.is_valid_session_name(sess):
        return
    clean = {
        str(k).strip(): str(v or '')
        for k, v in updates.items()
        if str(k).strip() in kmux_ctl.PERSISTED_PANE_VARS
    }
    if not clean:
        return
    kmux_ctl.persist_pane_vars(sess, clean, pane_vars_dir=paths.pane_vars_dir())


def _write_remote_pane_vars_batch(host: str, batch: dict[str, dict[str, str]]) -> None:
    if not batch or not ssh_util.is_valid_host(host) or ssh_util.is_local_host(host):
        return
    from . import mux_bridge
    ok_rpc, _res_rpc, err_rpc = mux_bridge.rpc_call(
        host,
        'persist_pane_vars',
        {'batch': batch},
        timeout=3.0,
        require_cached_tunnel=True,
    )
    if ok_rpc or (err_rpc and err_rpc not in mux_bridge.RPC_FALLBACK_ERRORS):
        return
    remote_cmd = f"python3 -c 'import base64; exec(base64.b64decode(\"{_REMOTE_PERSIST_PANE_VARS_B64}\"))'"
    try:
        argv = ssh_util.ssh_argv(
            host,
            remote_cmd,
            disable_tty=True,
            mux_only=True,
            batch_mode=True,
            connect_timeout=2,
        )
        subprocess.run(
            argv,
            input=json.dumps(batch, separators=(',', ':')),
            capture_output=True,
            text=True,
            timeout=4.0,
            check=False,
        )
    except Exception:
        pass


def _drain_remote_pane_vars(host: str) -> None:
    try:
        while True:
            batch: dict[str, dict[str, str]] = {}
            with _PANE_VAR_PERSIST_LOCK:
                keys = [k for k in _PANE_VAR_PENDING if k[0] == host]
                if not keys:
                    _PANE_VAR_WORKERS.discard(host)
                    _PANE_VAR_THREADS.pop(host, None)
                    return
                for k in keys:
                    kv = _PANE_VAR_PENDING.pop(k, None)
                    if kv:
                        batch[k[1]] = kv
            if batch:
                _write_remote_pane_vars_batch(host, batch)
    finally:
        with _PANE_VAR_PERSIST_LOCK:
            _PANE_VAR_WORKERS.discard(host)
            _PANE_VAR_THREADS.pop(host, None)


def _persist_pane_vars_for_windows(windows: list[Any], updates: dict[str, str]) -> None:
    """Persist durable pane vars locally (sync atomic) or remotely (serialized non-blocking mux-only SSH)."""
    clean = {
        str(k).strip(): str(v or '')
        for k, v in updates.items()
        if str(k).strip() in kmux_ctl.PERSISTED_PANE_VARS
    }
    if not clean or not windows:
        return
    local_sessions: set[str] = set()
    remote_pairs: list[tuple[str, str]] = []
    seen_remote: set[tuple[str, str]] = set()
    for w in windows:
        if w is None or getattr(w, 'destroyed', False):
            continue
        host, sess = _pane_host_and_session(w)
        if not sess or sess.isdigit() or not zmx.is_valid_session_name(sess):
            continue
        if not host or ssh_util.is_local_host(host):
            local_sessions.add(sess)
        elif ssh_util.is_valid_host(host):
            pair = (host, sess)
            if pair not in seen_remote:
                seen_remote.add(pair)
                remote_pairs.append(pair)

    for sess in sorted(local_sessions):
        _persist_local_pane_vars(sess, clean)

    if not remote_pairs:
        return

    hosts_to_start: list[str] = []
    with _PANE_VAR_PERSIST_LOCK:
        for host, sess in remote_pairs:
            entry = _PANE_VAR_PENDING.setdefault((host, sess), {})
            entry.update(clean)
            if host not in _PANE_VAR_WORKERS:
                _PANE_VAR_WORKERS.add(host)
                hosts_to_start.append(host)
        for host in hosts_to_start:
            t = threading.Thread(
                target=_drain_remote_pane_vars,
                args=(host,),
                name=f'kitty-mux-panevars-{host}',
                daemon=True,
            )
            _PANE_VAR_THREADS[host] = t
            t.start()


def _wait_remote_pane_vars_for_tests(timeout: float = 2.0) -> None:
    """Join any in-flight remote pane-vars persistence threads (test helper)."""
    deadline = threading.Event()
    while True:
        with _PANE_VAR_PERSIST_LOCK:
            threads = list(_PANE_VAR_THREADS.values())
        if not threads:
            return
        for t in threads:
            t.join(timeout=timeout)
        with _PANE_VAR_PERSIST_LOCK:
            if not _PANE_VAR_THREADS:
                return
            if deadline.is_set():
                return
            deadline.set()


def handle_nav_or_swap(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    action = args[1]
    raw_dir = args[2] if len(args) > 2 else 'left'
    direction = {'up': 'top', 'down': 'bottom'}.get(raw_dir, raw_dir)
    if tab is None:
        return
    if action == 'nav':
        cur_name = (
            getattr(tab, '_current_layout_name', '')
            or getattr(getattr(tab, 'current_layout', None), 'name', '')
            or ''
        ).strip().lower()
        if cur_name == 'stack' or cur_name.startswith('stack:'):
            with suppress(Exception):
                tab.goto_layout('splits')
        with suppress(Exception):
            tab.neighboring_window(direction)
    else:
        with suppress(Exception):
            tab.move_window(direction)


def _same_window(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return False
    if a is b:
        return True
    aid = getattr(a, 'id', None)
    bid = getattr(b, 'id', None)
    return aid is not None and aid == bid


def _is_tab_muted(live_ws: list[Any]) -> bool:
    return tab_model.is_tab_muted(live_ws)


def _is_managed_window(w: Any) -> bool:
    uv = getattr(w, 'user_vars', None) or {}
    if uv.get('shpool_session'):
        return True
    ident = registry.resolve_pane_identity(w, register=False)
    return bool(ident and ident.get('session'))


def _classify_alert_window_detail(w: Any, t_title: str, *, tab_name: str = '') -> tuple[bool, bool, bool]:
    """Return `(is_high, is_low, has_pane_low)` for `w`.

    `has_pane_low` is True only for per-pane Low-tier signals (`running` agent, numeric
    `pin_badge`, or `tab_badge`) and False when Low-tier comes solely from the tab-wide
    `notify_priority='low'` ("Always in alert cycle") setting.
    """
    pinfo = tab_model.classify_pane_alert(
        user_vars=getattr(w, 'user_vars', None) or {},
        agent_status=telemetry.effective_agent_status(w),
        needs_attention=bool(getattr(w, 'needs_attention', False)),
        has_notification=(telemetry.get_notification(w.id) is not None),
        in_attach_grace=telemetry.is_window_in_shpool_attach_grace(w),
        window_title=(getattr(w, 'title', '') or '').strip(),
        tab_name=(tab_name or '').strip(),
        tab_title=(t_title or '').strip(),
    )
    is_high = bool(pinfo['is_high'])
    is_low = bool(pinfo['is_low'])
    has_pane_low = (
        is_low
        and (
            pinfo['agent_status'] == 'running'
            or bool(tab_model.BADGE_NUM_RE.match(pinfo['pin_badge']))
            or bool(pinfo['tab_badge'])
        )
    )
    return (is_high, is_low, has_pane_low)


def _classify_alert_window(w: Any, t_title: str, *, tab_name: str = '') -> tuple[bool, bool]:
    is_high, is_low, _ = _classify_alert_window_detail(w, t_title, tab_name=tab_name)
    return (is_high, is_low)


def _classify_alert_tab(
    cand_tab: Any,
    *,
    exclude_window: Any = None,
    start_after_window: Any = None,
) -> tuple[Any, Any]:
    high_w = None
    aux_high_w = None
    low_w = None
    aux_low_w = None
    t_name = (getattr(cand_tab, 'name', '') or '').strip()
    t_title = (getattr(cand_tab, 'title', '') or '').strip()
    live_ws = [w for w in getattr(cand_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
    if not live_ws or _is_tab_muted(live_ws):
        return (None, None)
    ordered_ws = live_ws
    if start_after_window is not None:
        for idx, w in enumerate(live_ws):
            if _same_window(w, start_after_window):
                ordered_ws = live_ws[idx + 1:] + live_ws[:idx + 1]
                break
    for w in ordered_ws:
        if exclude_window is not None and _same_window(w, exclude_window):
            continue
        is_high, is_low = _classify_alert_window(w, t_title, tab_name=t_name)
        is_aux = registry.is_aux_window(w)
        if is_high:
            if not is_aux and high_w is None:
                high_w = w
            elif is_aux and aux_high_w is None:
                aux_high_w = w
        if is_low:
            if not is_aux and low_w is None:
                low_w = w
            elif is_aux and aux_low_w is None:
                aux_low_w = w
        if high_w is not None and low_w is not None:
            break
    eff_high = high_w or aux_high_w
    eff_low = low_w
    if eff_low is None and aux_low_w is not None:
        # When only an aux pane (e.g. vcs-dash with a review badge) triggers Low tier in
        # another tab, land focus on the tab's primary non-aux pane rather than the aux drawer.
        non_aux_cands = [
            w for w in live_ws
            if not registry.is_aux_window(w)
            and (exclude_window is None or not _same_window(w, exclude_window))
        ]
        if non_aux_cands:
            primary = tab_model.select_primary_window(
                non_aux_cands,
                getattr(cand_tab, 'active_window', None),
                is_aux_fn=registry.is_aux_window,
                is_managed_fn=_is_managed_window,
            )
            eff_low = primary or non_aux_cands[0]
        else:
            eff_low = aux_low_w
    return (eff_high, eff_low)


def _classify_cur_tab_splits(cur_tab: Any, cur_active_win: Any) -> tuple[Any, Any, Any, Any]:
    """Classify non-active split panes in `cur_tab` in a single pass, split around `cur_active_win`.

    Skips aux panes (e.g. `vcs-dash`) and bare tab-wide `notify_priority='low'` panes for
    same-tab Low-tier jumps so alert cycling moves on to the next tab instead of bouncing
    between splits in the tab the user is already viewing.
    """
    t_name = (getattr(cur_tab, 'name', '') or '').strip()
    t_title = (getattr(cur_tab, 'title', '') or '').strip()
    live_ws = [w for w in getattr(cur_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
    if not live_ws or _is_tab_muted(live_ws):
        return (None, None, None, None)
    if cur_active_win is None:
        hw, lw = _classify_alert_tab(cur_tab)
        return (hw, lw, None, None)

    split_idx = -1
    for idx, w in enumerate(live_ws):
        if _same_window(w, cur_active_win):
            split_idx = idx
            break
    if split_idx >= 0:
        after_ws = live_ws[split_idx + 1:]
        before_ws = live_ws[:split_idx]
    else:
        after_ws = [w for w in live_ws if not _same_window(w, cur_active_win)]
        before_ws = []

    after_hw = after_lw = before_hw = before_lw = None
    for w in after_ws:
        is_high, _is_low, has_pane_low = _classify_alert_window_detail(w, t_title, tab_name=t_name)
        is_aux = registry.is_aux_window(w)
        if is_high and after_hw is None:
            after_hw = w
        if has_pane_low and not is_aux and after_lw is None:
            after_lw = w
        if after_hw is not None and after_lw is not None:
            break
    for w in before_ws:
        is_high, _is_low, has_pane_low = _classify_alert_window_detail(w, t_title, tab_name=t_name)
        is_aux = registry.is_aux_window(w)
        if is_high and before_hw is None:
            before_hw = w
        if has_pane_low and not is_aux and before_lw is None:
            before_lw = w
        if before_hw is not None and before_lw is not None:
            break
    return (after_hw, after_lw, before_hw, before_lw)


def _has_clearable_alert(w: Any) -> bool:
    if w is None or getattr(w, 'destroyed', False):
        return False
    if getattr(w, 'needs_attention', False):
        return True
    wid = getattr(w, 'id', None)
    if wid is not None and telemetry.get_notification(wid) is not None:
        return True
    if getattr(w, 'last_cmd_end_notification', None) is not None:
        return True
    return tab_model.program_status_to_agent_status(w) in ('done', 'error')


def _resolve_tab_manager_for_tab(boss: Any, cur_tab: Any, fallback_window: Any = None) -> Any:
    tm_cur = None
    if cur_tab is not None:
        tm_ref = getattr(cur_tab, 'tab_manager_ref', None)
        if callable(tm_ref):
            with suppress(Exception):
                tm_cur = tm_ref()
    if tm_cur is None and fallback_window is not None:
        os_wid_cur = shpool_state.os_window_id_for_window(fallback_window)
        if os_wid_cur is not None:
            tm_cur = (getattr(boss, 'os_window_map', None) or {}).get(os_wid_cur)
    if tm_cur is None:
        tm_cur = getattr(boss, 'active_tab_manager', None)
    return tm_cur


def _mark_all_tab_bars_dirty(boss: Any, extra_tm: Any = None) -> None:
    dirty_tms = list(getattr(boss, 'all_tab_managers', ()) or ())
    if extra_tm is not None and extra_tm not in dirty_tms:
        dirty_tms.append(extra_tm)
    for dtm in dirty_tms:
        with suppress(Exception):
            dtm.mark_tab_bar_dirty()


def _win_id(w: Any) -> int | None:
    return getattr(w, 'id', None) if w is not None else None


def _is_unvisited_high(w: Any, visited: dict[int, str]) -> bool:
    wid = _win_id(w)
    return wid is None or visited.get(wid) != 'high'


def _is_unvisited_low(w: Any, visited: dict[int, str]) -> bool:
    wid = _win_id(w)
    return wid is None or wid not in visited


def _find_unvisited_tab_split(cand_tab: Any, visited: dict[int, str], *, want_high: bool) -> Any:
    """Find an unvisited High or Low split pane in a multi-pane tab when its primary match was already visited."""
    t_name = (getattr(cand_tab, 'name', '') or '').strip()
    t_title = (getattr(cand_tab, 'title', '') or '').strip()
    live_ws = [w for w in getattr(cand_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
    if len(live_ws) <= 1 or _is_tab_muted(live_ws):
        return None
    non_aux_cand = None
    aux_cand = None
    for w in live_ws:
        is_high, is_low = _classify_alert_window(w, t_title, tab_name=t_name)
        if want_high:
            if not is_high or not _is_unvisited_high(w, visited):
                continue
        else:
            if not is_low or not _is_unvisited_low(w, visited):
                continue
        if not registry.is_aux_window(w):
            non_aux_cand = w
            break
        if aux_cand is None:
            aux_cand = w
    if non_aux_cand is not None:
        return non_aux_cand
    return aux_cand if want_high else None


def _classify_cur_tab_splits_for_cycle(
    cur_tab: Any,
    cur_active_win: Any,
    visited: dict[int, str],
) -> tuple[Any, Any, Any, Any, Any, Any, Any, Any]:
    """Scan non-active splits in `cur_tab` around `cur_active_win`, tracking unvisited vs fallback candidates."""
    t_name = (getattr(cur_tab, 'name', '') or '').strip()
    t_title = (getattr(cur_tab, 'title', '') or '').strip()
    live_ws = [w for w in getattr(cur_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
    if not live_ws or _is_tab_muted(live_ws):
        return (None, None, None, None, None, None, None, None)
    if cur_active_win is None:
        hw, lw = _classify_alert_tab(cur_tab)
        uhw = hw if (hw is not None and _is_unvisited_high(hw, visited)) else None
        ulw = lw if (lw is not None and _is_unvisited_low(lw, visited)) else None
        return (uhw, hw, ulw, lw, None, None, None, None)

    split_idx = -1
    for idx, w in enumerate(live_ws):
        if _same_window(w, cur_active_win):
            split_idx = idx
            break
    if split_idx >= 0:
        after_ws = live_ws[split_idx + 1:]
        before_ws = live_ws[:split_idx]
    else:
        after_ws = [w for w in live_ws if not _same_window(w, cur_active_win)]
        before_ws = []

    def _scan(ws: list[Any]) -> tuple[Any, Any, Any, Any]:
        unvis_hw = any_hw = unvis_lw = any_lw = None
        for w in ws:
            is_high, _is_low, has_pane_low = _classify_alert_window_detail(w, t_title, tab_name=t_name)
            is_aux = registry.is_aux_window(w)
            if is_high:
                if any_hw is None:
                    any_hw = w
                if unvis_hw is None and _is_unvisited_high(w, visited):
                    unvis_hw = w
            if has_pane_low and not is_aux:
                if any_lw is None:
                    any_lw = w
                if unvis_lw is None and _is_unvisited_low(w, visited):
                    unvis_lw = w
            if unvis_hw is not None and unvis_lw is not None:
                break
        return (unvis_hw, any_hw, unvis_lw, any_lw)

    a_uhw, a_hw, a_ulw, a_lw = _scan(after_ws)
    b_uhw, b_hw, b_ulw, b_lw = _scan(before_ws)
    return (a_uhw, a_hw, a_ulw, a_lw, b_uhw, b_hw, b_ulw, b_lw)


def handle_next_alert(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    global _ALERT_CYCLE_LAST_WID, _ALERT_CYCLE_LAST_TS
    all_tms = list(getattr(boss, 'all_tab_managers', ()) or ())
    tm = getattr(boss, 'active_tab_manager', None)
    if tm is None and tab is not None:
        tm = _resolve_tab_manager_for_tab(boss, tab, fallback_window=window)
    if tm is None and all_tms:
        tm = all_tms[0]
    if tm is None:
        return
    if tm not in all_tms:
        all_tms.insert(0, tm)

    cur_tabs = list(getattr(tm, 'tabs', ()) or ())
    cur_tab = getattr(tm, 'active_tab', None)
    raw_idx = getattr(tm, 'active_tab_idx', None)
    if raw_idx is None and cur_tab is not None and cur_tab in cur_tabs:
        cur_idx = cur_tabs.index(cur_tab)
    else:
        cur_idx = int(raw_idx or 0)
    if cur_tabs:
        cur_idx = cur_idx % len(cur_tabs)
        if cur_tab is None:
            cur_tab = cur_tabs[cur_idx]

    cur_active_win = getattr(cur_tab, 'active_window', None) if cur_tab is not None else None
    if cur_active_win is None and window is not None and cur_tab is not None:
        if any(_same_window(w, window) for w in getattr(cur_tab, 'windows', ())):
            cur_active_win = window

    other_tab_entries: list[tuple[Any, Any]] = []
    if cur_tabs:
        for i in range(cur_idx + 1, len(cur_tabs)):
            if cur_tabs[i] is not cur_tab:
                other_tab_entries.append((tm, cur_tabs[i]))
    tm_pos = all_tms.index(tm)
    for otm in all_tms[tm_pos + 1:] + all_tms[:tm_pos]:
        for ot in getattr(otm, 'tabs', ()) or ():
            other_tab_entries.append((otm, ot))
    if cur_tabs:
        for i in range(0, cur_idx):
            if cur_tabs[i] is not cur_tab:
                other_tab_entries.append((tm, cur_tabs[i]))

    if cur_tab is None and not other_tab_entries:
        return

    now_m = time.monotonic()
    cur_wid = _win_id(cur_active_win)
    continuing_cycle = (
        _ALERT_CYCLE_LAST_WID is not None
        and cur_wid is not None
        and cur_wid == _ALERT_CYCLE_LAST_WID
        and (now_m - _ALERT_CYCLE_LAST_TS) <= _ALERT_CYCLE_TIMEOUT_SECONDS
    )
    if not continuing_cycle:
        _ALERT_CYCLE_VISITED.clear()

    if cur_active_win is not None and cur_wid is not None:
        cur_t_name = (getattr(cur_tab, 'name', '') or '').strip() if cur_tab is not None else ''
        cur_t_title = (getattr(cur_tab, 'title', '') or '').strip() if cur_tab is not None else ''
        cur_is_high, cur_is_low = _classify_alert_window(cur_active_win, cur_t_title, tab_name=cur_t_name)
        if cur_is_high:
            _ALERT_CYCLE_VISITED[cur_wid] = 'high'
        elif cur_is_low:
            # Demote transient High alerts that cleared on focus to 'low' if still Low.
            _ALERT_CYCLE_VISITED[cur_wid] = 'low'
        else:
            # Cleared on focus -> remove from visited so any new alert preempts immediately.
            _ALERT_CYCLE_VISITED.pop(cur_wid, None)

    def _jump_to(
        target_tm: Any,
        cand_tab: Any,
        cand_win: Any,
        tier: str,
        *,
        wrapped: bool = False,
    ) -> None:
        global _ALERT_CYCLE_LAST_WID, _ALERT_CYCLE_LAST_TS
        if wrapped:
            _ALERT_CYCLE_VISITED.clear()
        twid = _win_id(cand_win)
        if twid is not None:
            _ALERT_CYCLE_VISITED[twid] = tier
            _ALERT_CYCLE_LAST_WID = twid
            _ALERT_CYCLE_LAST_TS = now_m
        else:
            _ALERT_CYCLE_LAST_WID = None
            _ALERT_CYCLE_LAST_TS = 0.0
        _activate_matched_tab(
            boss,
            target_tm,
            cand_tab,
            target_win=cand_win,
            focus_os_window=(target_tm is not tm),
        )

    after_uhw = after_hw = after_ulw = after_lw = None
    before_uhw = before_hw = before_ulw = before_lw = None
    if cur_tab is not None:
        (
            after_uhw,
            after_hw,
            after_ulw,
            after_lw,
            before_uhw,
            before_hw,
            before_ulw,
            before_lw,
        ) = _classify_cur_tab_splits_for_cycle(cur_tab, cur_active_win, _ALERT_CYCLE_VISITED)
    if after_uhw is not None:
        _jump_to(tm, cur_tab, after_uhw, 'high')
        return

    fallback_high: tuple[Any, Any, Any] | None = (tm, cur_tab, after_hw) if after_hw is not None else None
    unvisited_low: tuple[Any, Any, Any] | None = (tm, cur_tab, after_ulw) if after_ulw is not None else None
    fallback_low: tuple[Any, Any, Any] | None = (tm, cur_tab, after_lw) if after_lw is not None else None

    for cand_tm, cand_tab in other_tab_entries:
        hw, lw = _classify_alert_tab(cand_tab)
        if hw is not None:
            if _is_unvisited_high(hw, _ALERT_CYCLE_VISITED):
                _jump_to(cand_tm, cand_tab, hw, 'high')
                return
            if fallback_high is None:
                fallback_high = (cand_tm, cand_tab, hw)
            alt_hw = _find_unvisited_tab_split(cand_tab, _ALERT_CYCLE_VISITED, want_high=True)
            if alt_hw is not None:
                _jump_to(cand_tm, cand_tab, alt_hw, 'high')
                return
        if lw is not None:
            if _is_unvisited_low(lw, _ALERT_CYCLE_VISITED):
                if unvisited_low is None:
                    unvisited_low = (cand_tm, cand_tab, lw)
            else:
                if fallback_low is None:
                    fallback_low = (cand_tm, cand_tab, lw)
                if unvisited_low is None:
                    alt_lw = _find_unvisited_tab_split(cand_tab, _ALERT_CYCLE_VISITED, want_high=False)
                    if alt_lw is not None:
                        unvisited_low = (cand_tm, cand_tab, alt_lw)

    if before_uhw is not None:
        _jump_to(tm, cur_tab, before_uhw, 'high')
        return
    if before_hw is not None and fallback_high is None:
        fallback_high = (tm, cur_tab, before_hw)
    if before_ulw is not None and unvisited_low is None:
        unvisited_low = (tm, cur_tab, before_ulw)
    if before_lw is not None and fallback_low is None:
        fallback_low = (tm, cur_tab, before_lw)

    if unvisited_low is not None:
        target_tm, target_tab, target_win = unvisited_low
        _jump_to(target_tm, target_tab, target_win, 'low')
        return

    if fallback_high is not None:
        target_tm, target_tab, target_win = fallback_high
        _jump_to(target_tm, target_tab, target_win, 'high', wrapped=True)
        return

    if fallback_low is not None:
        target_tm, target_tab, target_win = fallback_low
        _jump_to(target_tm, target_tab, target_win, 'low', wrapped=True)
        return

    _ALERT_CYCLE_VISITED.clear()
    _ALERT_CYCLE_LAST_WID = None
    _ALERT_CYCLE_LAST_TS = 0.0

    if cur_tab is not None:
        cur_live_ws = [w for w in getattr(cur_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
        if not _is_tab_muted(cur_live_ws) and _has_clearable_alert(cur_active_win):
            cleared = False
            with suppress(Exception):
                cleared = bool(
                    telemetry.clear_tab_alerts(
                        boss, cur_tab, fallback_window=cur_active_win, from_draw=False
                    )
                )
            if cleared:
                _mark_all_tab_bars_dirty(boss, extra_tm=tm)
                return

    common.notify(boss, target_window_id, 'Kitty', 'No active alerts, pending items, or running agents')


def _is_legacy_always_pane(w: Any) -> bool:
    """Return True if `w` carries a pre-`notify_always` bare `notify_priority='low'` toggle.

    App-emitted passive alerts pair `notify_priority='low'` with `tab_badge` or `pin_badge`;
    a bare `notify_priority='low'` with neither badge is a legacy user Always toggle.
    """
    uv = getattr(w, 'user_vars', None) or {}
    if (uv.get('notify_priority') or '').strip().lower() != 'low':
        return False
    return not ((uv.get('tab_badge') or '').strip() or (uv.get('pin_badge') or '').strip())


def handle_toggle_notify_mode(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    cur_tab = (window.tabref() if (window is not None and hasattr(window, 'tabref')) else None) or tab
    if cur_tab is None:
        return
    live_ws = [w for w in getattr(cur_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
    if not live_ws:
        return
    is_muted = any(((getattr(w, 'user_vars', None) or {}).get('notify_suppress') or '').strip() == '1' for w in live_ws)
    is_always = any(
        ((getattr(w, 'user_vars', None) or {}).get('notify_always') or '').strip() == '1'
        or _is_legacy_always_pane(w)
        for w in live_ws
    )
    next_mode = 'muted' if (not is_muted and not is_always) else ('always' if is_muted else 'regular')

    def _apply_vars(target_ws: list[Any], var_updates: dict[str, str]) -> None:
        if not target_ws:
            return
        normal_ws: list[Any] = []
        legacy_ws: list[Any] = []
        for w in target_ws:
            is_legacy = _is_legacy_always_pane(w)
            uv = getattr(w, 'user_vars', None)
            if isinstance(uv, dict):
                eff = {**var_updates, 'notify_priority': ''} if is_legacy else var_updates
                for k, val in eff.items():
                    if val:
                        uv[k] = val
                    else:
                        uv.pop(k, None)
            (legacy_ws if is_legacy else normal_ws).append(w)
        if normal_ws:
            _persist_pane_vars_for_windows(normal_ws, var_updates)
        if legacy_ws:
            _persist_pane_vars_for_windows(legacy_ws, {**var_updates, 'notify_priority': ''})

    if next_mode == 'muted':
        _apply_vars(live_ws, {'notify_suppress': '1', 'notify_always': ''})
    elif next_mode == 'always':
        non_aux = [w for w in live_ws if not registry.is_aux_window(w)]
        aux_ws = [w for w in live_ws if registry.is_aux_window(w)]
        if non_aux:
            _apply_vars(non_aux, {'notify_suppress': '', 'notify_always': '1'})
            if aux_ws:
                _apply_vars(aux_ws, {'notify_suppress': '', 'notify_always': ''})
        else:
            _apply_vars(live_ws, {'notify_suppress': '', 'notify_always': '1'})
    else:
        _apply_vars(live_ws, {'notify_suppress': '', 'notify_always': ''})

    if next_mode == 'muted':
        with suppress(Exception):
            try:
                telemetry.clear_tab_alerts(
                    boss, cur_tab, fallback_window=window, from_draw=False, all_panes=True
                )
            except TypeError:
                telemetry.clear_tab_alerts(boss, cur_tab, fallback_window=window, from_draw=False)

    tm_cur = _resolve_tab_manager_for_tab(boss, cur_tab, fallback_window=window or live_ws[0])
    cur_ow = getattr(tm_cur, 'os_window_id', None) if tm_cur is not None else None
    if cur_ow is not None:
        with suppress(Exception):
            ws_sync.schedule_save(boss, cur_ow)
    _mark_all_tab_bars_dirty(boss, extra_tm=tm_cur)
    label_map = {
        'muted': 'Muted (suppressed)',
        'always': 'Always in alert cycle (low priority)',
        'regular': 'Regular',
    }
    common.notify(boss, target_window_id, 'Tab Notifications', label_map[next_mode])


def _activate_matched_tab(
    boss: Any,
    matched_tm: Any,
    matched_tab: Any,
    *,
    target_win: Any = None,
    focus_os_window: bool = True,
) -> None:
    target_ow = getattr(matched_tm, 'os_window_id', None)
    cur_tab_on_tm = getattr(matched_tm, 'active_tab', None)
    in_win_ws = shpool_state.get_workspaces_in_os_window(target_ow) if target_ow is not None else ()
    ws_snames = {m['session_name'] for m in in_win_ws if m.get('session_name')}
    raw_target_sn = shpool_state.tab_session_name(matched_tab)
    target_key = shpool_state.canonical_session_key(raw_target_sn, ws_snames)
    if cur_tab_on_tm is not None and cur_tab_on_tm is not matched_tab and target_ow is not None:
        raw_cur_sn = shpool_state.tab_session_name(cur_tab_on_tm)
        cur_key = shpool_state.canonical_session_key(raw_cur_sn, ws_snames)
        if cur_key != target_key:
            shpool_state.record_session_active_tab(
                target_ow, cur_key, getattr(cur_tab_on_tm, 'id', None)
            )
    unzoomed = False
    if target_win is not None:
        unzoomed = telemetry.unzoom_tab_if_switching_pane(matched_tab, target_win)
    if cur_tab_on_tm is not matched_tab:
        with suppress(Exception):
            matched_tm.set_active_tab(matched_tab)
    if target_win is not None:
        with suppress(Exception):
            matched_tab.set_active_window(target_win)
    if unzoomed and target_ow is not None and raw_target_sn:
        with suppress(Exception):
            ws_sync.schedule_save(boss, target_ow, session_name=raw_target_sn)
    if raw_target_sn and (target_key != '__local__' or not ws_snames):
        with suppress(Exception):
            from kitty.session import append_to_session_history
            append_to_session_history(raw_target_sn)
    if focus_os_window:
        common.focus_os_window_safe(target_ow)
    with suppress(Exception):
        shpool_state.sync_tab_bar_filter(boss)
    with suppress(Exception):
        ctl_server.sync_servers_for_boss(boss)
    _mark_all_tab_bars_dirty(boss, extra_tm=matched_tm)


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


def _local_window_cwd(w: Any) -> str:
    if w is None:
        return ''
    with suppress(Exception):
        return (getattr(w, 'cwd_of_child', '') or '').strip()
    return ''


def _build_tabs_snapshot(boss: Any, cur_ow: int | None) -> list[dict[str, Any]]:
    sb_cfg = tab_model.statusbar_config()
    cwds_by_host: dict[str, dict[str, str]] = {}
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
            active_w = getattr(cand_tab, 'active_window', None)
            primary_win = tab_model.select_primary_window(
                live_ws,
                active_w,
                is_aux_fn=registry.is_aux_window,
                is_managed_fn=_is_managed_window,
            ) or live_ws[0]
            t_name = (getattr(cand_tab, 'name', '') or '').strip()
            raw_cand_title = (getattr(cand_tab, 'title', '') or '').strip()
            t_title = (getattr(primary_win, 'title', '') or raw_cand_title or '').strip()
            if t_title in tab_model.TRANSIENT_PROCESS_TITLES:
                t_title = ''

            def _resolve_cwd(_w: Any, ctx: dict[str, Any]) -> str:
                h = (ctx.get('host') or '').strip()
                s = (ctx.get('session') or '').strip()
                if h and s:
                    if h not in cwds_by_host:
                        cwds_by_host[h] = telemetry.get_cached_session_cwds(h)
                    live_c = (cwds_by_host[h].get(s) or '').strip()
                    if live_c:
                        return live_c
                return (ctx.get('cwd') or '').strip()

            cur_layout = (
                getattr(cand_tab, '_current_layout_name', '')
                or getattr(getattr(cand_tab, 'current_layout', None), 'name', '')
            )
            summary = tab_model.summarize_tab(
                live_ws,
                active_window=active_w,
                explicit_name=t_name,
                raw_tab_title=t_title,
                tab_obj_title=raw_cand_title,
                layout_name=cur_layout,
                num_windows=len(live_ws),
                is_aux_fn=registry.is_aux_window,
                is_managed_fn=_is_managed_window,
                agent_status_fn=telemetry.effective_agent_status,
                has_notification_fn=lambda w: telemetry.get_notification(w.id) is not None,
                in_attach_grace_fn=telemetry.is_window_in_shpool_attach_grace,
                context_fn=shpool_state.detect_remote_context,
                resolve_cwd_fn=_resolve_cwd,
                local_cwd_fn=_local_window_cwd,
                is_local_host_fn=telemetry.is_local_host,
                fallback_label=f'tab {seq}',
                sb_cfg=sb_cfg,
            )

            ws_meta_t = shpool_state.get_workspace_for_window(primary_win)
            host = (ws_meta_t.get('host') if ws_meta_t else None) or (summary['host'] or 'local')
            host_disp = tab_model.display_host(host, sb_cfg=sb_cfg) if host != 'local' else 'local'
            raw_sn = shpool_state.tab_session_name(cand_tab) or '__local__'
            t_sn = raw_sn if raw_sn in ws_snames_ow else '__local__'
            ws_name = (
                (ws_meta_t.get('ws_name') or ws_meta_t.get('ws_id'))
                if ws_meta_t
                else ('local' if (host == 'local' or t_sn == '__local__') else t_sn)
            )
            color = shpool_state.get_or_assign_session_color(t_sn) if t_sn != '__local__' else 'teal'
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
                'pin_icon': summary['pin_icon'],
                'pin_badge': summary['pin_badge'],
                'tab_badge': summary['tab_badge'],
                'agent_status': summary['agent_status'],
                'has_alert': summary['has_alert'],
                'notify_suppress': summary['notify_suppress'],
                'notify_always': summary['notify_always'],
                'notify_priority': summary['notify_priority'],
                'label': summary['label'],
                'title': t_title,
                'is_active': (cand_tab is active_t),
            })
    return tabs_snapshot


def handle_find_tab(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    cur_ow = shpool_state.os_window_id_for_window(window) or getattr(boss.active_tab_manager, 'os_window_id', None)
    if len(args) > 2 and args[2].strip():
        q = ' '.join(args[2:]).strip()
        ql = q.lower()
        sb_cfg = tab_model.statusbar_config()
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
                        cwd = (telemetry.get_cached_session_cwd(host, sess) or '').strip()
                    if not cwd:
                        cwd = (w_ctx.get('cwd') or '').strip()
                    if not cwd and not host:
                        cwd = _local_window_cwd(w)
                    if cwd:
                        ws_dir = tab_model.workspace_or_dir(cwd, sb_cfg=sb_cfg).strip()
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


def _resolve_pane_cwd_for_match(w: Any) -> str:
    cwd = ''
    with suppress(Exception):
        cwd = (telemetry.resolve_window_cwd(w) or '').strip()
    if not cwd:
        uv = getattr(w, 'user_vars', None) or {}
        cwd = (uv.get('remote_cwd') or '').strip()
    if not cwd:
        raw_c = getattr(w, 'cwd', None)
        if isinstance(raw_c, str):
            cwd = raw_c.strip()
    if not cwd:
        with suppress(Exception):
            coc = getattr(w, 'cwd_of_child', None)
            val = coc() if callable(coc) else coc
            if isinstance(val, str):
                cwd = val.strip()
    return cwd


def _goto_host_matches(tab_host: str, want_host_raw: str) -> bool:
    """Return True iff `tab_host` satisfies a `[goto]` entry's `host` filter (exact, alias, `local`, or glob)."""
    raw = (want_host_raw or '').strip()
    if not raw:
        return True
    h = (tab_host or '').strip()
    if ssh_util.is_local_host(raw):
        return (not h) or ssh_util.is_local_host(h)
    if any(ch in raw for ch in ('*', '?', '[')):
        if not h or ssh_util.is_local_host(h):
            return False
        low_pat = raw.lower()
        if fnmatch.fnmatchcase(h.lower(), low_pat):
            return True
        alias_h = tab_model.display_host(h).strip()
        return bool(alias_h) and fnmatch.fnmatchcase(alias_h.lower(), low_pat)
    resolved = mux_config.resolve_host_alias(raw).strip()
    if not h or ssh_util.is_local_host(h):
        return False
    return h.lower() in (raw.lower(), resolved.lower())


def _resolve_tab_host_and_workspaces(primary_win: Any, live_ws: list[Any]) -> tuple[str, set[str]]:
    ws_meta = shpool_state.get_workspace_for_window(primary_win)
    if ws_meta is None:
        for w in live_ws:
            if w is not primary_win:
                ws_meta = shpool_state.get_workspace_for_window(w)
                if ws_meta is not None:
                    break
    uv = getattr(primary_win, 'user_vars', None) or {}
    tab_host = ((ws_meta.get('host') if ws_meta else None) or (uv.get('shpool_host') or '')).strip()
    if not tab_host:
        with suppress(Exception):
            ctx = shpool_state.detect_remote_context(primary_win)
            tab_host = (ctx.get('host') or '').strip()
    ws_ids: set[str] = set()
    if ws_meta:
        for key in ('ws_name', 'ws_id'):
            val = (ws_meta.get(key) or '').strip().lower()
            if val:
                ws_ids.add(val)
    for key in ('shpool_ws_name', 'shpool_ws_id'):
        val = (uv.get(key) or '').strip().lower()
        if val:
            ws_ids.add(val)
    return (tab_host, ws_ids)


def _collect_os_window_goto_contexts(boss: Any, active_window: Any) -> list[tuple[str, set[str]]]:
    """Return ordered `(host, workspace_ids)` context signals for the focused OS window.

    Index 0 is the active pane/tab context (highest precedence), followed by distinct
    sibling tab contexts within the same OS window.
    """
    cur_tm = None
    active_tab = None
    if active_window is not None:
        with suppress(Exception):
            tabref = getattr(active_window, 'tabref', None)
            active_tab = tabref() if callable(tabref) else None
        if active_tab is not None:
            with suppress(Exception):
                tmref = getattr(active_tab, 'tab_manager_ref', None)
                cur_tm = tmref() if callable(tmref) else None
        if cur_tm is None and boss is not None:
            cur_ow = shpool_state.os_window_id_for_window(active_window)
            if cur_ow is not None:
                cur_tm = getattr(boss, 'os_window_map', {}).get(cur_ow)
    if cur_tm is None and boss is not None:
        cur_tm = getattr(boss, 'active_tab_manager', None)
    if active_window is None and cur_tm is not None:
        active_tab = getattr(cur_tm, 'active_tab', None)
        active_window = getattr(active_tab, 'active_window', None) if active_tab is not None else None

    contexts: list[tuple[str, set[str]]] = []
    seen: set[tuple[str, frozenset[str]]] = set()

    def _add_ctx(host_val: str, ws_ids: set[str]) -> None:
        eff_host = (host_val or '').strip() or ssh_util.LOCAL_HOST_ALIAS
        ws_clean = {str(w).strip().lower() for w in (ws_ids or ()) if str(w).strip()}
        sig = (eff_host.lower(), frozenset(ws_clean))
        if sig in seen:
            return
        seen.add(sig)
        contexts.append((eff_host, ws_clean))

    if active_window is not None:
        live_active = (
            [w for w in getattr(active_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
            if active_tab is not None
            else [active_window]
        ) or [active_window]
        act_host, act_ws = _resolve_tab_host_and_workspaces(active_window, live_active)
        _add_ctx(act_host, act_ws)

    if cur_tm is not None:
        for cand_tab in getattr(cur_tm, 'tabs', ()):
            live_ws = [w for w in getattr(cand_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
            if not live_ws:
                continue
            primary_win = tab_model.select_primary_window(
                live_ws,
                getattr(cand_tab, 'active_window', None),
                is_aux_fn=registry.is_aux_window,
                is_managed_fn=_is_managed_window,
            ) or live_ws[0]
            tab_host, tab_ws = _resolve_tab_host_and_workspaces(primary_win, live_ws)
            _add_ctx(tab_host, tab_ws)

    return contexts


def _find_pinned_tab(
    boss: Any,
    icon: str,
    title_re_raw: str,
    cwd_re_raw: str = '',
    *,
    host: str = '',
    workspace: str = '',
    active_window: Any = None,
) -> tuple[Any, Any]:
    title_pat = None
    if title_re_raw:
        with suppress(re.error):
            title_pat = re.compile(title_re_raw, re.IGNORECASE)
    cwd_pat = None
    if cwd_re_raw:
        with suppress(re.error):
            cwd_pat = re.compile(cwd_re_raw, re.IGNORECASE)
    want_host = (host or '').strip()
    want_ws = (workspace or '').strip().lower()
    cur_ow = (
        shpool_state.os_window_id_for_window(active_window)
        if active_window is not None
        else None
    )
    if cur_ow is None:
        cur_ow = getattr(getattr(boss, 'active_tab_manager', None), 'os_window_id', None)

    best_rank: tuple[int, ...] | None = None
    best_target: tuple[Any, Any] = (None, None)
    seq = 0
    for cand_tm in boss.all_tab_managers:
        ow_id = getattr(cand_tm, 'os_window_id', None)
        ow_pen = 0 if (cur_ow is not None and ow_id == cur_ow) else 1
        for cand_tab in getattr(cand_tm, 'tabs', ()):
            live_ws = [w for w in getattr(cand_tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
            if not live_ws:
                continue
            seq += 1
            primary_win = tab_model.select_primary_window(
                live_ws,
                getattr(cand_tab, 'active_window', None),
                is_aux_fn=registry.is_aux_window,
                is_managed_fn=_is_managed_window,
            ) or live_ws[0]
            tab_host, tab_ws_ids = _resolve_tab_host_and_workspaces(primary_win, live_ws)
            if want_host and not _goto_host_matches(tab_host, want_host):
                continue
            ws_pen = 0 if (not want_ws or want_ws in tab_ws_ids) else 1

            pin_wins = (
                [
                    w
                    for w in live_ws
                    if ((getattr(w, 'user_vars', None) or {}).get('pin_icon') or '').strip() == icon
                ]
                if icon
                else []
            )
            has_pin = bool(pin_wins)
            primary_has_pin = any(w is primary_win for w in pin_wins)
            non_aux_ws = [w for w in live_ws if not registry.is_aux_window(w)]
            single_non_aux = (len(non_aux_ws) or len(live_ws)) == 1

            need_cwd = (title_pat is not None) or (cwd_pat is not None)
            primary_cwd = _resolve_pane_cwd_for_match(primary_win) if need_cwd else ''
            other_cwds = [_resolve_pane_cwd_for_match(w) for w in live_ws if w is not primary_win] if need_cwd else []

            primary_title_match = False
            pin_title_match = False
            any_title_match = False
            if title_pat is not None:
                explicit_tab_name = (getattr(cand_tab, 'name', '') or '').strip()
                cand_tab_title = (getattr(cand_tab, 'title', '') or '').strip()
                primary_uv = getattr(primary_win, 'user_vars', None) or {}
                primary_title = (getattr(primary_win, 'title', '') or '').strip()
                primary_tab_name = (primary_uv.get('tab_name') or '').strip()
                primary_ws_label = tab_model.workspace_or_dir(primary_cwd).strip() if primary_cwd else ''

                primary_names: list[str] = [explicit_tab_name, primary_tab_name, primary_title]
                if single_non_aux or explicit_tab_name or (cand_tab_title and cand_tab_title == primary_title):
                    primary_names.append(cand_tab_title)
                if not explicit_tab_name and primary_ws_label:
                    primary_names.append(primary_ws_label)

                pin_pane_names: list[str] = []
                for pw in pin_wins:
                    puv = getattr(pw, 'user_vars', None) or {}
                    pin_pane_names.append((puv.get('tab_name') or '').strip())
                    pin_pane_names.append((getattr(pw, 'title', '') or '').strip())
                    pw_cwd = primary_cwd if pw is primary_win else _resolve_pane_cwd_for_match(pw)
                    if pw_cwd:
                        pin_pane_names.append(tab_model.workspace_or_dir(pw_cwd).strip())

                secondary_names: list[str] = [cand_tab_title]
                if explicit_tab_name and primary_ws_label:
                    secondary_names.append(primary_ws_label)
                for w, c in zip((w for w in live_ws if w is not primary_win), other_cwds):
                    uv = getattr(w, 'user_vars', None) or {}
                    secondary_names.append((uv.get('tab_name') or '').strip())
                    secondary_names.append((getattr(w, 'title', '') or '').strip())
                    if c:
                        secondary_names.append(tab_model.workspace_or_dir(c).strip())

                primary_title_match = any(nm and title_pat.search(nm) for nm in primary_names)
                pin_title_match = primary_title_match or any(nm and title_pat.search(nm) for nm in pin_pane_names)
                any_title_match = pin_title_match or any(nm and title_pat.search(nm) for nm in secondary_names)

            primary_cwd_match = bool(cwd_pat and primary_cwd and cwd_pat.search(primary_cwd))
            any_cwd_match = primary_cwd_match or bool(cwd_pat and any(c and cwd_pat.search(c) for c in other_cwds))

            if has_pin:
                if primary_has_pin or pin_title_match or title_pat is None:
                    rank = (
                        0,
                        ow_pen,
                        ws_pen,
                        0 if primary_has_pin else 1,
                        0 if single_non_aux else 1,
                        0 if (title_pat is None or pin_title_match) else 1,
                        0 if primary_cwd_match else 1,
                        seq,
                    )
                else:
                    rank = (
                        1,
                        ow_pen,
                        ws_pen,
                        0 if any_title_match else 1,
                        0 if single_non_aux else 1,
                        0 if primary_cwd_match else 1,
                        0,
                        seq,
                    )
            elif primary_title_match:
                rank = (
                    2,
                    ow_pen,
                    ws_pen,
                    0 if primary_cwd_match else 1,
                    0 if single_non_aux else 1,
                    0,
                    0,
                    seq,
                )
            elif primary_cwd_match:
                rank = (
                    3,
                    ow_pen,
                    ws_pen,
                    0 if any_title_match else 1,
                    0 if single_non_aux else 1,
                    0,
                    0,
                    seq,
                )
            elif any_title_match:
                rank = (
                    4,
                    ow_pen,
                    ws_pen,
                    0 if any_cwd_match else 1,
                    0 if single_non_aux else 1,
                    0,
                    0,
                    seq,
                )
            elif any_cwd_match:
                rank = (
                    5,
                    ow_pen,
                    ws_pen,
                    0 if single_non_aux else 1,
                    0,
                    0,
                    0,
                    seq,
                )
            else:
                continue

            if best_rank is None or rank < best_rank:
                best_rank = rank
                best_target = (cand_tm, cand_tab)

    return best_target


def handle_goto_tab(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    if len(args) < 3:
        return
    icon = args[2].strip()
    title_re_raw = args[3].strip() if len(args) > 3 else ''
    label = (args[4].strip() if len(args) > 4 else '') or icon
    matched_tm, matched_tab = _find_pinned_tab(boss, icon, title_re_raw, active_window=window)
    if matched_tab is None or matched_tm is None:
        common.notify(boss, target_window_id, 'Goto', f'{label} tab not found')
        return
    _activate_matched_tab(boss, matched_tm, matched_tab)


def _dispatch_goto_action(act_str: str, target_window_id: int, boss: Any, window: Any, tab: Any) -> bool:
    try:
        toks = shlex.split(act_str)
    except ValueError:
        toks = act_str.split()
    if not toks:
        return False
    act_name = toks[0]
    if act_name == 'goto_key':
        return False
    act_args = ['kitten', *toks]

    handler = HANDLERS.get(act_name)
    if handler is None:
        import importlib
        for mod_name in ('actions_workspace', 'actions_transfer', 'actions_admin'):
            with suppress(ImportError):
                mod = importlib.import_module(f'{__package__}.{mod_name}')
                handler = getattr(mod, 'HANDLERS', {}).get(act_name)
                if handler is not None:
                    break
    if handler is not None:
        handler(act_args, target_window_id, boss, window, tab)
        return True

    from . import plugins as mux_plugins
    return bool(mux_plugins.dispatch_action(act_name, act_args, target_window_id, boss))


def _find_open_workspace_for_host(
    boss: Any,
    target_host: str,
    *,
    preferred_workspace: str = '',
    active_window: Any = None,
) -> tuple[int, Any, dict[str, Any]] | None:
    """Find an open non-detached managed workspace on `target_host` (preferring `preferred_workspace`, then active)."""
    want_host = ssh_util.LOCAL_HOST_ALIAS if ssh_util.is_local_host(target_host) else target_host.strip()
    want_ws = (preferred_workspace or '').strip().lower()

    def _matches_host(meta: dict[str, Any]) -> bool:
        if meta.get('detached'):
            return False
        mh = (meta.get('host') or '').strip()
        return _goto_host_matches(mh, want_host)

    def _matches_ws_name(meta: dict[str, Any]) -> bool:
        if not want_ws:
            return True
        return (
            (meta.get('ws_name') or '').strip().lower() == want_ws
            or (meta.get('ws_id') or '').strip().lower() == want_ws
        )

    # 1. Active workspace if it matches host (and preferred_workspace if given)
    if active_window is not None:
        cur_ow = shpool_state.os_window_id_for_window(active_window)
        cur_ws = shpool_state.get_workspace_for_window(active_window)
        if cur_ow is not None and cur_ws is not None and _matches_host(cur_ws) and _matches_ws_name(cur_ws):
            tm = boss.os_window_map.get(cur_ow)
            if tm is not None:
                return (cur_ow, tm, cur_ws)

    # 2. Scan all open OS windows / workspaces
    fallback_hit: tuple[int, Any, dict[str, Any]] | None = None
    for cand_tm in getattr(boss, 'all_tab_managers', ()):
        ow = getattr(cand_tm, 'os_window_id', None)
        if ow is None:
            continue
        for meta in shpool_state.get_workspaces_in_os_window(ow):
            if not _matches_host(meta):
                continue
            if _matches_ws_name(meta):
                return (ow, cand_tm, meta)
            if not want_ws and fallback_hit is None:
                fallback_hit = (ow, cand_tm, meta)
    return fallback_hit


def _launch_goto_fallback(boss: Any, window: Any, entry: dict[str, Any]) -> None:
    """Launch `entry['cmd']` when a `[goto]` tab isn't open (managed workspace tab, standalone tab, or overlay)."""
    cmd = (entry.get('cmd') or '').strip()
    if not cmd:
        return
    icon = (entry.get('icon') or '').strip()
    label = (entry.get('label') or '').strip() or icon or 'goto'
    cwd = (entry.get('cwd') or '').strip()
    ltype = (entry.get('launch_type') or 'tab').strip().lower()
    raw_host = (entry.get('host') or '').strip()
    preferred_ws = (entry.get('workspace') or '').strip()

    if raw_host:
        target_host = ssh_util.LOCAL_HOST_ALIAS if ssh_util.is_local_host(raw_host) else mux_config.resolve_host_alias(raw_host)
    else:
        ws_cur = shpool_state.get_workspace_for_window(window) if window is not None else None
        ctx_cur = shpool_state.detect_remote_context(window) if window is not None else {}
        target_host = ((ws_cur.get('host') if ws_cur else None) or ctx_cur.get('host') or ssh_util.LOCAL_HOST_ALIAS).strip()
        if not target_host:
            target_host = ssh_util.LOCAL_HOST_ALIAS
    is_local = ssh_util.is_local_host(target_host)

    if ltype == 'overlay':
        title_str = f' {icon} {label} ' if icon else label
        launch_args: list[str] = ['--type=overlay', f'--title={title_str}', '--var=auto_hide_bar=0']
        if is_local:
            if cwd:
                launch_args.append(f'--cwd={os.path.expanduser(cwd)}')
            launch_args.extend(['sh', '-lc', cmd])
        else:
            remote_script = f'cd {shlex.quote(cwd)} && {cmd}' if cwd else cmd
            launch_args.extend([
                f'--var=shpool_host={target_host}',
                telemetry.SSH_BIN, '-t', '-o', 'ConnectTimeout=6',
                target_host,
                f'bash -lc {shlex.quote(remote_script)}',
            ])
        boss.launch(*launch_args)
        return

    # launch_type == 'tab': prefer attaching into an open managed workspace on target_host
    ws_hit = _find_open_workspace_for_host(
        boss, target_host, preferred_workspace=preferred_ws, active_window=window
    )
    if ws_hit is not None:
        dst_ow, dst_tm, ws_meta = ws_hit
        ws_sname = ws_meta.get('session_name') or shpool_state.make_kitty_session_name(ws_meta['host'], ws_meta['ws_id'])
        cur_ow = shpool_state.os_window_id_for_window(window) if window is not None else None
        if cur_ow != dst_ow:
            with suppress(Exception):
                from kitty.fast_data_types import focus_os_window
                focus_os_window(dst_ow)
        # Ensure an existing tab in the target workspace is active so Kitty creates the new tab in the right OS window
        for t_cand in getattr(dst_tm, 'tabs', ()):
            if shpool_state.tab_session_name(t_cand) == ws_sname:
                if getattr(dst_tm, 'active_tab', None) is not t_cand:
                    with suppress(Exception):
                        dst_tm.set_active_tab(t_cand)
                break
        seq = shpool_state.allocate_next_pane_seq(dst_ow, session_name=ws_sname)
        sess = shpool_mux.make_pty_name(ws_meta['ws_id'], seq)
        extra_opts = [f'--tab-title={label}'] if label else None
        new_win = common.launch_remote_shpool(
            boss,
            ws_meta['host'],
            sess,
            cwd or None,
            'tab',
            ws_id=ws_meta['ws_id'],
            ws_name=ws_meta.get('ws_name'),
            client_id=ws_meta.get('client_id'),
            pin_icon=icon,
            title=label,
            exec_cmd=cmd,
            extra_opts=extra_opts,
        )
        if new_win is not None and icon:
            _persist_pane_vars_for_windows([new_win], {'pin_icon': icon})
        ws_sync.schedule_save(boss, dst_ow, session_name=ws_sname)
        return

    # Standalone tab fallback when no managed workspace is open on target_host
    if not is_local and any(ch in target_host for ch in ('*', '?', '[')):
        return
    launch_args = ['--type=tab']
    if label:
        launch_args.append(f'--tab-title={label}')
    if icon:
        launch_args.append(f'--var=pin_icon={icon}')
    if is_local:
        if cwd:
            launch_args.append(f'--cwd={os.path.expanduser(cwd)}')
        launch_args.extend(['sh', '-lc', cmd])
    else:
        remote_script = f'cd {shlex.quote(cwd)} && {cmd}' if cwd else cmd
        launch_args.extend([
            f'--var=shpool_host={target_host}',
            telemetry.SSH_BIN, '-t', '-o', 'ConnectTimeout=6',
            target_host,
            f'bash -lc {shlex.quote(remote_script)}',
        ])
    boss.launch(*launch_args)


def handle_goto_key(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    """Dispatch `Cmd+G <key>` using `[goto]` (and per-OS-window `[goto.hosts.<selector>]`) entries."""
    if len(args) < 3:
        return
    key = args[2].strip()
    if not key:
        return
    ow_contexts = _collect_os_window_goto_contexts(boss, window)
    entry = mux_config.get_goto_entry(key, os_window_contexts=ow_contexts)
    if entry is None:
        return
    act = (entry.get('action') or '').strip()
    if act:
        _dispatch_goto_action(act, target_window_id, boss, window, tab)
        return
    icon = (entry.get('icon') or '').strip()
    title_re = (entry.get('title_regex') or '').strip()
    cwd_re = (entry.get('cwd_regex') or '').strip()
    host = (entry.get('host') or '').strip()
    workspace = (entry.get('workspace') or '').strip()
    label = (entry.get('label') or '').strip() or icon or key
    if icon or title_re or cwd_re:
        matched_tm, matched_tab = _find_pinned_tab(
            boss,
            icon,
            title_re,
            cwd_re,
            host=host,
            workspace=workspace,
            active_window=window,
        )
        if matched_tab is not None and matched_tm is not None:
            _activate_matched_tab(boss, matched_tm, matched_tab)
            return
    if entry.get('cmd'):
        _launch_goto_fallback(boss, window, entry)
        return
    common.notify(boss, target_window_id, 'Goto', f'{label} tab not found')


def handle_pin_tab(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    if window is None:
        return
    cur_tab = (window.tabref() if hasattr(window, 'tabref') else None) or tab
    icon = args[2].strip() if len(args) > 2 else ''
    os_wid_cur = shpool_state.os_window_id_for_window(window) or getattr(boss.active_tab_manager, 'os_window_id', None)
    if icon:
        uv_win = getattr(window, 'user_vars', None)
        if isinstance(uv_win, dict):
            uv_win['pin_icon'] = icon
        _persist_pane_vars_for_windows([window], {'pin_icon': icon})
    else:
        targets = list(getattr(cur_tab, 'windows', ())) if cur_tab is not None else [window]
        live_targets = [w for w in targets if not getattr(w, 'destroyed', False)]
        for w in live_targets:
            uv_w = getattr(w, 'user_vars', None)
            if isinstance(uv_w, dict):
                uv_w.pop('pin_icon', None)
        _persist_pane_vars_for_windows(live_targets, {'pin_icon': ''})
    tm_cur = _resolve_tab_manager_for_tab(boss, cur_tab, fallback_window=window)
    if tm_cur is not None:
        with suppress(Exception):
            tm_cur.mark_tab_bar_dirty()
    ws_meta = shpool_state.get_workspace_for_window(window)
    if ws_meta and os_wid_cur is not None:
        sname = shpool_state.window_session_name(window)
        ws_sync.schedule_save(boss, os_wid_cur, session_name=sname or None)


def _apply_tab_rename(boss: Any, cur_tab: Any, new_title: str) -> None:
    if cur_tab is None:
        return
    clean_title = (new_title or '').strip()
    with suppress(Exception):
        cur_tab.set_title(clean_title)
    live_targets = [
        w for w in (getattr(cur_tab, 'windows', ()) or ())
        if not getattr(w, 'destroyed', False)
    ]
    if clean_title and live_targets:
        unpinned: list[Any] = []
        for w in live_targets:
            uv_w = getattr(w, 'user_vars', None)
            if isinstance(uv_w, dict) and (uv_w.get('pin_icon') or '').strip():
                uv_w.pop('pin_icon', None)
                unpinned.append(w)
        if unpinned:
            _persist_pane_vars_for_windows(unpinned, {'pin_icon': ''})
    ref_win = getattr(cur_tab, 'active_window', None) or (live_targets[0] if live_targets else None)
    tm_cur = _resolve_tab_manager_for_tab(boss, cur_tab, fallback_window=ref_win)
    if tm_cur is not None:
        with suppress(Exception):
            tm_cur.mark_tab_bar_dirty()
    if ref_win is not None:
        os_wid_cur = (
            shpool_state.os_window_id_for_window(ref_win)
            or getattr(tm_cur, 'os_window_id', None)
        )
        ws_meta = shpool_state.get_workspace_for_window(ref_win)
        if ws_meta and os_wid_cur is not None:
            sname = shpool_state.window_session_name(ref_win)
            ws_sync.schedule_save(boss, os_wid_cur, session_name=sname or None)


def handle_rename_tab(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    """Rename the current tab via Kitty's native prompt and unpin it when given a custom name."""
    cur_tab = (window.tabref() if (window is not None and hasattr(window, 'tabref')) else None) or tab
    if cur_tab is None:
        return
    if len(args) > 2:
        raw = args[2]
        if raw in ('""', "''"):
            raw = ''
        if raw not in ('" "', "' '"):
            _apply_tab_rename(boss, cur_tab, raw)
            return
    ren_wid = getattr(cur_tab, 'renaming_in_window', 0)
    if ren_wid:
        existing = boss.window_id_map.get(ren_wid) if hasattr(boss, 'window_id_map') else None
        if existing is not None and existing in getattr(cur_tab, 'windows', ()):
            with suppress(Exception):
                cur_tab.set_active_window(existing)
            return
    prefilled = (
        ''
        if (len(args) > 2 and args[2] in ('" "', "' '"))
        else ((getattr(cur_tab, 'name', '') or getattr(cur_tab, 'title', '') or '').strip())
    )
    tab_id = getattr(cur_tab, 'id', None)

    def _on_rename_done(new_title: str) -> None:
        t_obj = boss.tab_for_id(tab_id) if (tab_id is not None and hasattr(boss, 'tab_for_id')) else cur_tab
        if t_obj is None:
            return
        with suppress(Exception):
            t_obj.renaming_in_window = 0
        _apply_tab_rename(boss, t_obj, new_title)

    prompt = 'Enter the new title for this tab below. An empty title will cause the default title to be used.'
    overlay_win = boss.get_line(
        prompt,
        _on_rename_done,
        window=getattr(cur_tab, 'active_window', None) or window,
        initial_value=prefilled,
        window_title='Rename tab',
    )
    if overlay_win is not None:
        with suppress(Exception):
            cur_tab.renaming_in_window = overlay_win.id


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
    'goto_key': handle_goto_key,
    'pin_tab': handle_pin_tab,
    'rename_tab': handle_rename_tab,
    'goto_last_tab': handle_goto_last_tab,
}
