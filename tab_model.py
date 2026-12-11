"""Pure canonical tab, primary-pane, and alert model for kitty-mux.

Shared single source of truth for ``tab_bar.py``, ``actions_nav.py``, and
``kmux_tree.py``. Contains zero Kitty runtime imports so it works identically
under both macOS System Python 3.9+ and Kitty's embedded Python interpreter.
"""

from __future__ import annotations

from contextlib import suppress
from functools import lru_cache
import os
import re
from typing import Any, Callable, Collection, Sequence

from . import config as mux_config

AGENT_ICONS: dict[str, str] = {
    'running': '\u2726',      # ✦
    'idle': '\u2727',         # ✧
    'needs_input': '?',
    'done': '\u2714',         # ✔
    'error': '\u2716',        # ✖
}

AGENT_STATUS_RANK: dict[str, int] = {
    'needs_input': 5,
    'error': 4,
    'done': 3,
    'running': 2,
    'idle': 1,
}

# OSC 7501 (Kitty `window.program_status`) state mapping and urgency order.
OSC7501_STATE_MAP: dict[str, str] = {
    'working': 'running',
    'blocked': 'needs_input',
    'done': 'done',
    'error': 'error',
    'idle': 'idle',
}

OSC7501_URGENCY: dict[str, int] = {
    'blocked': 4,
    'error': 3,
    'done': 2,
    'working': 1,
    'idle': 0,
}


def _enum_or_str(val: Any) -> str:
    if val is None:
        return ''
    raw = getattr(val, 'value', val)
    return str(raw).strip() if raw is not None else ''


def _normalize_program_status_record(rec: Any) -> dict[str, Any] | None:
    if rec is None:
        return None
    if isinstance(rec, dict):
        state = _enum_or_str(rec.get('state')).lower()
        if not state:
            return None
        prog_raw = rec.get('progress')
        progress = int(prog_raw) if isinstance(prog_raw, int) and not isinstance(prog_raw, bool) else None
        return {
            'id': str(rec.get('id') or '').strip(),
            'state': state,
            'kind': _enum_or_str(rec.get('kind')).lower(),
            'progress': progress,
            'app': str(rec.get('app') or '').strip(),
            'title': str(rec.get('title') or '').strip(),
            'msg': str(rec.get('msg') or '').strip(),
        }
    state = _enum_or_str(getattr(rec, 'state', None)).lower()
    if not state:
        return None
    prog_raw = getattr(rec, 'progress', None)
    progress = int(prog_raw) if isinstance(prog_raw, int) and not isinstance(prog_raw, bool) else None
    return {
        'id': str(getattr(rec, 'id', '') or '').strip(),
        'state': state,
        'kind': _enum_or_str(getattr(rec, 'kind', None)).lower(),
        'progress': progress,
        'app': str(getattr(rec, 'app', '') or '').strip(),
        'title': str(getattr(rec, 'title', '') or '').strip(),
        'msg': str(getattr(rec, 'msg', '') or '').strip(),
    }


def extract_program_status_record(source: Any) -> dict[str, Any] | None:
    """Extract the most urgent OSC 7501 record from a Kitty window, dict, ProgramStatus, or record list."""
    if source is None:
        return None
    ps = source
    if isinstance(source, dict):
        if 'program_status' in source:
            ps = source.get('program_status')
        elif 'state' in source:
            return _normalize_program_status_record(source)
        else:
            return None
    elif hasattr(source, 'program_status') and not hasattr(source, 'most_urgent'):
        ps = getattr(source, 'program_status', None)

    if ps is None:
        return None

    most_urgent_fn = getattr(ps, 'most_urgent', None)
    if callable(most_urgent_fn):
        with suppress(Exception):
            top = most_urgent_fn()
            if top is None:
                return None
            rec = _normalize_program_status_record(top)
            if rec is not None and not rec['app']:
                app_for_fn = getattr(ps, 'app_for', None)
                if callable(app_for_fn):
                    with suppress(Exception):
                        rec['app'] = str(app_for_fn(top) or '').strip()
            return rec

    as_list_fn = getattr(ps, 'as_list', None)
    if callable(as_list_fn):
        with suppress(Exception):
            ps = as_list_fn()

    if isinstance(ps, dict):
        return _normalize_program_status_record(ps)

    if isinstance(ps, (list, tuple)):
        best: dict[str, Any] | None = None
        best_urg = -1
        for item in ps:
            norm = _normalize_program_status_record(item)
            if norm is None:
                continue
            urg = OSC7501_URGENCY.get(norm['state'], -1)
            # On equal urgency, prefer later records (matching Kitty's OrderedDict recency order).
            if urg >= best_urg:
                best_urg = urg
                best = norm
        return best

    return _normalize_program_status_record(ps)


def program_status_to_agent_status(source: Any) -> str:
    """Map Kitty OSC 7501 `program_status` to canonical agent status (`running|needs_input|done|error|idle`)."""
    rec = extract_program_status_record(source)
    if rec is None:
        return ''
    return OSC7501_STATE_MAP.get(rec['state'], '')

# Gated on pin_icon: extracts trailing count/countdown badges like `·0m`, `·now`, `(3)`, `·25m`.
PIN_TITLE_COUNT_RE = re.compile(r'(?:·|\()([1-9][0-9]*[a-z]*|0m|now)\)?$')
BADGE_NUM_RE = re.compile(r'^[1-9][0-9]*$')
VCS_UNRESOLVED_RE = re.compile(r'\uf0e5\s*([0-9]+)')
VCS_SUBMIT_RE = re.compile(r'\uf427\s*([0-9]+)')

SHELL_TITLE_RE = re.compile(
    r'^(?:-?(?:bash|zsh|fish|sh)|login|kitty)(?:\s+(?:/|~(?:/|$)).*)?$',
    re.IGNORECASE,
)
USER_HOST_TITLE_RE = re.compile(r'^[^\s@]+@[^\s:]+:')
CMD_PATH_TITLE_RE = re.compile(r'^\S+\s+(?:/|~(?:/|$))')
TRANSIENT_PROCESS_TITLES = frozenset(('python3', 'python', 'ssh'))


def statusbar_config(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return the `[statusbar]` config table."""
    raw = cfg if cfg is not None else mux_config.load_config()
    sb = raw.get('statusbar') if isinstance(raw, dict) else None
    return sb if isinstance(sb, dict) else {}


def display_host(host: str, *, sb_cfg: dict[str, Any] | None = None) -> str:
    """Resolve `host` through `[statusbar.host_aliases]` if configured."""
    h = (host or '').strip()
    if not h:
        return ''
    cfg = sb_cfg if sb_cfg is not None else statusbar_config()
    aliases = cfg.get('host_aliases') or {}
    if isinstance(aliases, dict) and h in aliases:
        mapped = str(aliases[h]).strip()
        if mapped:
            return mapped
    return h


@lru_cache(maxsize=32)
def _compile_patterns_tuple(raw: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    compiled: list[re.Pattern[str]] = []
    for pat in raw:
        with suppress(re.error):
            compiled.append(re.compile(pat))
    return tuple(compiled)


def compile_path_workspace_patterns(
    raw_patterns: Sequence[str] | None = None,
    *,
    sb_cfg: dict[str, Any] | None = None,
) -> list[re.Pattern[str]]:
    """Compile and cache configured `path_workspace_patterns` regexes."""
    if raw_patterns is None:
        cfg = sb_cfg if sb_cfg is not None else statusbar_config()
        src = cfg.get('path_workspace_patterns') or ()
    else:
        src = raw_patterns
    raw = tuple(str(p) for p in src if p)
    return list(_compile_patterns_tuple(raw))


def compile_ignore_title_patterns(
    raw_patterns: Sequence[str] | None = None,
    *,
    sb_cfg: dict[str, Any] | None = None,
) -> list[re.Pattern[str]]:
    """Compile and cache configured `ignore_title_patterns` regexes."""
    if raw_patterns is None:
        cfg = sb_cfg if sb_cfg is not None else statusbar_config()
        src = cfg.get('ignore_title_patterns') or ()
    else:
        src = raw_patterns
    raw = tuple(str(p) for p in src if p)
    return list(_compile_patterns_tuple(raw))


def workspace_or_dir(
    path: str | None,
    *,
    sb_cfg: dict[str, Any] | None = None,
    patterns: Sequence[re.Pattern[str]] | None = None,
    home_dirs: Collection[str] | None = None,
) -> str:
    """Resolve a path to a configured workspace match, `~`, or directory basename."""
    if not path:
        return ''
    p = path.strip()
    if not p:
        return ''
    if p in ('~', '~/'):
        return '~'
    if p == '/':
        return '/'
    p = p.rstrip('/')
    cfg = sb_cfg if sb_cfg is not None else statusbar_config()
    rx_list = patterns if patterns is not None else compile_path_workspace_patterns(sb_cfg=cfg)
    for rx in rx_list:
        m = rx.match(p)
        if m and m.lastindex:
            return m.group(1)
    home = os.path.expanduser('~').rstrip('/')
    raw_homes = home_dirs if home_dirs is not None else (cfg.get('home_dirs') or ())
    extra_homes = {str(h).rstrip('/') for h in raw_homes if h}
    if p == home or p in extra_homes:
        return '~'
    if p.startswith('/home/') and p.count('/') == 2:
        return '~'
    return os.path.basename(p) or '/'


def is_meaningful_app_title(
    title: str,
    local_cwd: str | None = None,
    *,
    sb_cfg: dict[str, Any] | None = None,
) -> bool:
    """Return True iff `title` is a meaningful app title rather than shell/path boilerplate."""
    t = (title or '').strip()
    if not t:
        return False
    if t == '~' or t.startswith(('~/', '/')):
        return False
    if SHELL_TITLE_RE.match(t) or USER_HOST_TITLE_RE.match(t) or CMD_PATH_TITLE_RE.match(t):
        return False
    if local_cwd and t in (local_cwd, workspace_or_dir(local_cwd, sb_cfg=sb_cfg)):
        return False
    for rx in compile_ignore_title_patterns(sb_cfg=sb_cfg):
        if rx.search(t):
            return False
    return True


def extract_title_badge(titles: str | Sequence[str], *, pin_icon: str) -> str:
    """Extract a trailing count/alert badge from title candidate(s), strictly gated on `pin_icon`."""
    if not (pin_icon or '').strip():
        return ''
    cands = (titles,) if isinstance(titles, str) else titles
    for raw_t in cands:
        t = (raw_t or '').strip()
        if not t:
            continue
        m = PIN_TITLE_COUNT_RE.search(t)
        if m:
            return m.group(1)
    return ''


def extract_pane_pin_badge(
    user_vars: dict[str, Any] | None,
    *,
    window_title: str = '',
    tab_name: str = '',
    tab_title: str = '',
    extra_titles: Sequence[str] = (),
) -> str:
    """Return pane `pin_badge`, with title-badge fallback strictly gated on `pin_icon`."""
    uv = user_vars if isinstance(user_vars, dict) else {}
    pb = (uv.get('pin_badge') or '').strip()
    if pb:
        return pb
    pi = (uv.get('pin_icon') or '').strip()
    if not pi:
        return ''
    cands: list[str] = [window_title, tab_name, tab_title]
    if extra_titles:
        cands.extend(extra_titles)
    return extract_title_badge(cands, pin_icon=pi)


def parse_vcs_badge_counts(tab_badge: str) -> tuple[int, int]:
    """Parse `(unresolved_count, submit_count)` from a pane `tab_badge` string."""
    tb = (tab_badge or '').strip()
    if not tb:
        return (0, 0)
    unresolved = sum(int(m.group(1)) for m in VCS_UNRESOLVED_RE.finditer(tb))
    submit = sum(int(m.group(1)) for m in VCS_SUBMIT_RE.finditer(tb))
    return (unresolved, submit)


def strip_vcs_badges(tab_badge: str) -> str:
    """Return non-VCS tokens remaining in `tab_badge` after removing unresolved/submit counts."""
    tb = (tab_badge or '').strip()
    if not tb:
        return ''
    rem = VCS_UNRESOLVED_RE.sub(' ', tb)
    rem = VCS_SUBMIT_RE.sub(' ', rem)
    return ' '.join(rem.split())


def _window_user_vars(w: Any) -> dict[str, Any]:
    if isinstance(w, dict):
        uv = w.get('user_vars')
        return uv if isinstance(uv, dict) else {}
    uv = getattr(w, 'user_vars', None)
    return uv if isinstance(uv, dict) else {}


def _is_window_destroyed(w: Any) -> bool:
    if w is None:
        return True
    if isinstance(w, dict):
        return bool(w.get('destroyed', False))
    return bool(getattr(w, 'destroyed', False))


def _window_title(w: Any) -> str:
    if w is None:
        return ''
    if isinstance(w, dict):
        return (w.get('title') or '').strip()
    return (getattr(w, 'title', '') or '').strip()


def _same_window(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return False
    if a is b:
        return True
    aid = a.get('id') if isinstance(a, dict) else getattr(a, 'id', None)
    bid = b.get('id') if isinstance(b, dict) else getattr(b, 'id', None)
    return aid is not None and aid == bid


def is_tab_muted(windows: Sequence[Any]) -> bool:
    """Return True iff any live pane in `windows` has `notify_suppress == '1'`."""
    for w in windows or ():
        if _is_window_destroyed(w):
            continue
        if (_window_user_vars(w).get('notify_suppress') or '').strip() == '1':
            return True
    return False


def _default_is_aux(w: Any) -> bool:
    return _window_user_vars(w).get('kmux_aux_pane') == '1'


def _default_is_managed(w: Any) -> bool:
    return bool((_window_user_vars(w).get('shpool_session') or '').strip())


def select_primary_window(
    windows: Sequence[Any],
    active_window: Any = None,
    *,
    is_aux_fn: Callable[[Any], bool] | None = None,
    is_managed_fn: Callable[[Any], bool] | None = None,
) -> Any:
    """Anchor a tab's identity/label to its primary pane rather than flipping on split focus.

    Selection precedence:
      1. First live non-aux managed pane (anchors workspace tabs even when focus
         moves into a secondary split pane in another directory).
      2. First live non-aux pane with workspace/remote hints (`remote_cwd` or `shpool_ws_id`).
      3. First live non-aux pane (anchors unmanaged multi-pane tabs consistently).
      4. When a tab contains ONLY aux panes: live `active_window` (if in the tab),
         else the first live pane.
    """
    live_ws = [w for w in (windows or ()) if not _is_window_destroyed(w)]
    if not live_ws:
        return active_window if (active_window is not None and not _is_window_destroyed(active_window)) else None

    aux_check = is_aux_fn if is_aux_fn is not None else _default_is_aux
    managed_check = is_managed_fn if is_managed_fn is not None else _default_is_managed

    non_aux = [w for w in live_ws if not aux_check(w)]
    if non_aux:
        for w in non_aux:
            if managed_check(w):
                return w
        for w in non_aux:
            uv_w = _window_user_vars(w)
            if uv_w.get('remote_cwd') or uv_w.get('shpool_ws_id'):
                return w
        return non_aux[0]

    if active_window is not None and not _is_window_destroyed(active_window):
        for w in live_ws:
            if _same_window(w, active_window):
                return w
    return live_ws[0]


def classify_pane_alert(
    *,
    user_vars: dict[str, Any] | None = None,
    agent_status: str = '',
    needs_attention: bool = False,
    has_notification: bool = False,
    in_attach_grace: bool = False,
    window_title: str = '',
    tab_name: str = '',
    tab_title: str = '',
    extra_titles: Sequence[str] = (),
) -> dict[str, Any]:
    """Classify a single pane's badges, agent display state, and High/Low alert tiers."""
    uv = user_vars if isinstance(user_vars, dict) else {}
    notify_suppress = (uv.get('notify_suppress') or '').strip() == '1'
    notify_always = (uv.get('notify_always') or '').strip() == '1'
    raw_prio = (uv.get('notify_priority') or '').strip().lower()
    notify_priority = raw_prio if raw_prio in ('high', 'low', 'none') else ''
    pin_icon = (uv.get('pin_icon') or '').strip()
    pin_badge = extract_pane_pin_badge(
        uv,
        window_title=window_title,
        tab_name=tab_name,
        tab_title=tab_title,
        extra_titles=extra_titles,
    )
    tab_badge = (uv.get('tab_badge') or '').strip()

    st = (agent_status or '').strip().lower()
    display_st = 'idle' if (in_attach_grace and st in ('done', 'error')) else st
    agent_icon = AGENT_ICONS.get(display_st, '')

    suppressed_pane = notify_suppress or (notify_priority == 'none' and not notify_always)
    if suppressed_pane:
        has_pin_alert = False
        has_alert_agent = False
        has_bell = False
        has_unread_notif = False
        is_high = False
        is_low = False
    else:
        has_pin_alert = pin_badge in ('0m', 'now')
        has_alert_agent = (not in_attach_grace) and (st in ('done', 'needs_input', 'error'))
        has_bell = (not in_attach_grace) and (st != 'running') and bool(needs_attention)
        has_unread_notif = (not in_attach_grace) and (st != 'running') and bool(has_notification)
        is_high = (
            has_bell
            or has_unread_notif
            or has_alert_agent
            or has_pin_alert
            or (notify_priority == 'high')
        )
        is_low = (
            (st == 'running')
            or bool(BADGE_NUM_RE.match(pin_badge))
            or bool(tab_badge)
            or notify_always
            or (notify_priority == 'low')
        )

    return {
        'notify_suppress': notify_suppress,
        'notify_always': notify_always,
        'notify_priority': notify_priority,
        'pin_icon': pin_icon,
        'pin_badge': pin_badge,
        'tab_badge': tab_badge,
        'agent_status': st,
        'display_agent_status': display_st,
        'agent_icon': agent_icon,
        'has_pin_alert': has_pin_alert,
        'has_alert_agent': has_alert_agent,
        'has_bell': has_bell,
        'has_unread_notif': has_unread_notif,
        'is_high': is_high,
        'is_low': is_low,
    }


def resolve_tab_label(
    *,
    explicit_name: str = '',
    script_tab_name: str = '',
    pin_icon: str = '',
    raw_tab_title: str = '',
    host: str = '',
    session: str = '',
    is_ws_pane: bool = False,
    remote_cwd: str = '',
    local_cwd: str = '',
    is_local_host: bool = False,
    fallback_label: str = '',
    sb_cfg: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Compute canonical `(label, resolved_cwd)` for a tab anchored to its primary pane."""
    cfg = sb_cfg if sb_cfg is not None else statusbar_config()
    exp = (explicit_name or '').strip()
    script = '' if exp else (script_tab_name or '').strip()
    raw_t = (raw_tab_title or '').strip()
    h = (host or '').strip()
    sess = (session or '').strip()

    eff_cwd = (remote_cwd or '').strip()
    if h:
        if not eff_cwd and is_local_host:
            eff_cwd = (local_cwd or '').strip()
    else:
        eff_cwd = (local_cwd or '').strip() or eff_cwd

    if exp:
        label = exp
    elif script:
        label = script
    elif (
        pin_icon
        and raw_t
        and raw_t not in TRANSIENT_PROCESS_TITLES
        and is_meaningful_app_title(raw_t, sb_cfg=cfg)
    ):
        label = raw_t
    elif h:
        short_host = display_host(h, sb_cfg=cfg)
        ws = workspace_or_dir(eff_cwd, sb_cfg=cfg)
        if is_ws_pane:
            allow_osc = (not sess) or bool(cfg.get('use_osc_title'))
            if allow_osc and is_meaningful_app_title(raw_t, eff_cwd, sb_cfg=cfg):
                label = raw_t
            else:
                label = ws or short_host
        elif sess and ws:
            label = sess if sess == ws else f'{sess}·{ws}'
        elif sess:
            label = sess
        elif ws and ws != '~':
            label = ws
        else:
            label = short_host
    else:
        if is_meaningful_app_title(raw_t, eff_cwd, sb_cfg=cfg):
            label = raw_t
        else:
            label = workspace_or_dir(eff_cwd, sb_cfg=cfg)
            if not label:
                cand_t = raw_t
                if cand_t == '~' or cand_t.startswith(('/', '~/')):
                    cand_t = workspace_or_dir(cand_t.split(':', 1)[0].strip(), sb_cfg=cfg)
                label = cand_t or fallback_label or 'local'

    if not label:
        label = fallback_label or 'local'
    return (label, eff_cwd)


def summarize_tab(
    windows: Sequence[Any],
    *,
    active_window: Any = None,
    explicit_name: str = '',
    raw_tab_title: str = '',
    tab_obj_title: str = '',
    layout_name: str = '',
    num_windows: int | None = None,
    tab_needs_attention: bool = False,
    is_aux_fn: Callable[[Any], bool] | None = None,
    is_managed_fn: Callable[[Any], bool] | None = None,
    agent_status_fn: Callable[[Any], str] | None = None,
    needs_attention_fn: Callable[[Any], bool] | None = None,
    has_notification_fn: Callable[[Any], bool] | None = None,
    in_attach_grace_fn: Callable[[Any], bool] | None = None,
    context_fn: Callable[[Any], dict[str, Any]] | None = None,
    resolve_cwd_fn: Callable[[Any, dict[str, Any]], str] | None = None,
    local_cwd_fn: Callable[[Any], str] | None = None,
    is_local_host_fn: Callable[[str], bool] | None = None,
    fallback_label: str = '',
    sb_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Produce the canonical tab summary shared by tab_bar, Cmd+A, Cmd+F, and Cmd+S."""
    cfg = sb_cfg if sb_cfg is not None else statusbar_config()
    live_ws = [w for w in (windows or ()) if not _is_window_destroyed(w)]
    primary_win = select_primary_window(
        live_ws,
        active_window,
        is_aux_fn=is_aux_fn,
        is_managed_fn=is_managed_fn,
    )

    raw_ctx: dict[str, Any] = {}
    if context_fn is not None and primary_win is not None:
        raw_ctx = context_fn(primary_win) or {}

    host_raw = raw_ctx.get('host')
    sess_raw = raw_ctx.get('session')
    host = (str(host_raw) if host_raw is not None else '').strip()
    sess = (str(sess_raw) if sess_raw is not None else '').strip()
    ws_id = (str(raw_ctx.get('ws_id') or '')).strip()
    ctx_cwd = (str(raw_ctx.get('cwd') or '')).strip()

    exp_name = (explicit_name or '').strip()
    clean_tab_title = (raw_tab_title or '').strip()
    clean_obj_title = (tab_obj_title or '').strip()
    extra_titles = (clean_obj_title,) if clean_obj_title else ()

    notify_suppress = is_tab_muted(live_ws)
    agent_statuses: list[str] = []
    agent_icons: list[str] = []
    best_agent_status = ''
    best_agent_rank = 0
    has_alert_agent = False
    has_unread_notif = False
    has_bell = False
    has_pin_alert = False
    has_high_alert = False
    has_low_alert = False
    pin_icon = ''
    pin_badge = ''
    tab_badges: list[str] = []
    has_high_prio = False
    has_low_prio = False
    notify_always = False
    all_none_prio = bool(live_ws)

    # Prefer primary_win's pin_icon if present before falling back to siblings.
    # When the tab has an explicit user-assigned name (`exp_name`) and primary_win is NOT pinned,
    # never let a secondary split pane's stale `pin_icon` hijack the tab into an icon-only pill.
    if primary_win is not None:
        pin_icon = (_window_user_vars(primary_win).get('pin_icon') or '').strip()

    for w in live_ws:
        uv_w = _window_user_vars(w)
        w_title = _window_title(w)
        if agent_status_fn is not None:
            st_w = agent_status_fn(w) or ''
        else:
            st_w = program_status_to_agent_status(w)
        if needs_attention_fn is not None:
            na_w = bool(needs_attention_fn(w))
        else:
            na_w = bool(w.get('needs_attention', False) if isinstance(w, dict) else getattr(w, 'needs_attention', False))
        notif_w = bool(has_notification_fn(w)) if has_notification_fn is not None else False
        grace_w = bool(in_attach_grace_fn(w)) if in_attach_grace_fn is not None else False

        pinfo = classify_pane_alert(
            user_vars=uv_w,
            agent_status=st_w,
            needs_attention=na_w,
            has_notification=notif_w,
            in_attach_grace=grace_w,
            window_title=w_title,
            tab_name=exp_name,
            tab_title=clean_tab_title,
            extra_titles=extra_titles,
        )

        if not pin_icon and pinfo['pin_icon'] and not exp_name:
            pin_icon = pinfo['pin_icon']
        pb_w = pinfo['pin_badge']
        if pb_w and (not pin_badge or (pb_w in ('0m', 'now') and pin_badge not in ('0m', 'now'))):
            pin_badge = pb_w
        tb_w = pinfo['tab_badge']
        if tb_w and tb_w not in tab_badges:
            tab_badges.append(tb_w)

        if pinfo.get('notify_always'):
            notify_always = True
        np_w = pinfo['notify_priority']
        if np_w == 'high':
            has_high_prio = True
        elif np_w == 'low':
            has_low_prio = True
        if np_w != 'none':
            all_none_prio = False

        disp_st = pinfo['display_agent_status']
        if disp_st in AGENT_ICONS:
            agent_statuses.append(disp_st)
            agent_icons.append(AGENT_ICONS[disp_st])
            rank = AGENT_STATUS_RANK.get(disp_st, 0)
            if rank > best_agent_rank:
                best_agent_rank = rank
                best_agent_status = disp_st

        if not notify_suppress:
            if pinfo['has_pin_alert']:
                has_pin_alert = True
            if pinfo['has_alert_agent']:
                has_alert_agent = True
            if pinfo['has_bell']:
                has_bell = True
            if pinfo['has_unread_notif']:
                has_unread_notif = True
            if pinfo['is_high']:
                has_high_alert = True
            if pinfo['is_low']:
                has_low_alert = True

    if has_high_prio:
        notify_priority = 'high'
    elif has_low_prio:
        notify_priority = 'low'
    elif all_none_prio:
        notify_priority = 'none'
    else:
        notify_priority = ''

    if not live_ws:
        has_bell = bool(tab_needs_attention)
        has_high_alert = has_bell

    if pin_icon and not pin_badge:
        fallback_pb = extract_title_badge(
            (exp_name, clean_tab_title, clean_obj_title, _window_title(primary_win)),
            pin_icon=pin_icon,
        )
        if fallback_pb:
            pin_badge = fallback_pb
            if pin_badge in ('0m', 'now') and not notify_suppress and (notify_priority != 'none' or notify_always):
                has_pin_alert = True
                has_high_alert = True

    eff_num_windows = num_windows if num_windows is not None else len(live_ws)
    is_zoomed = (layout_name == 'stack') and (eff_num_windows > 1)

    uv_primary = _window_user_vars(primary_win) if primary_win is not None else {}
    script_tab_name = '' if exp_name else (uv_primary.get('tab_name') or '').strip()

    primary_w_title = _window_title(primary_win) if primary_win is not None else ''
    clean_primary_title = '' if primary_w_title in TRANSIENT_PROCESS_TITLES else primary_w_title
    clean_effective_tab_title = '' if clean_tab_title in TRANSIENT_PROCESS_TITLES else clean_tab_title
    primary_is_active = (
        active_window is None
        or (primary_win is not None and _same_window(primary_win, active_window))
    )
    if primary_is_active:
        effective_raw_title = clean_effective_tab_title or clean_primary_title
    elif primary_win is not None:
        # Focus moved to a secondary/aux split pane; anchor title strictly to primary_win
        # so a secondary split's OSC title never leaks onto the tab label.
        effective_raw_title = clean_primary_title
    else:
        effective_raw_title = clean_effective_tab_title

    is_loc_host = (
        bool(is_local_host_fn(host))
        if (host and is_local_host_fn is not None)
        else (host == 'local')
    )
    resolved_remote_cwd = ''
    if resolve_cwd_fn is not None and primary_win is not None:
        resolved_remote_cwd = (resolve_cwd_fn(primary_win, raw_ctx) or '').strip()
    if not resolved_remote_cwd:
        resolved_remote_cwd = ctx_cwd

    resolved_local_cwd = ''
    if local_cwd_fn is not None and primary_win is not None:
        resolved_local_cwd = (local_cwd_fn(primary_win) or '').strip()

    is_ws_pane = bool(ws_id or uv_primary.get('shpool_ws_id') or sess.startswith(('kmux_', 'ws_')))
    label, resolved_cwd = resolve_tab_label(
        explicit_name=exp_name,
        script_tab_name=script_tab_name,
        pin_icon=pin_icon,
        raw_tab_title=effective_raw_title,
        host=host,
        session=sess,
        is_ws_pane=is_ws_pane,
        remote_cwd=resolved_remote_cwd,
        local_cwd=resolved_local_cwd,
        is_local_host=is_loc_host,
        fallback_label=fallback_label,
        sb_cfg=cfg,
    )

    return {
        'primary_window': primary_win,
        'host': host_raw,
        'session': sess_raw,
        'label': label,
        'raw_title': clean_tab_title,
        'primary_title': primary_w_title,
        'cwd': resolved_cwd,
        'agent_icons': ''.join(agent_icons[:3]),
        'agent_statuses': agent_statuses[:3],
        'agent_status': best_agent_status,
        'has_alert_agent': has_alert_agent,
        'has_unread_notif': has_unread_notif,
        'has_bell': has_bell,
        'has_pin_alert': has_pin_alert,
        'has_alert': has_high_alert,
        'has_high_alert': has_high_alert,
        'has_low_alert': has_low_alert,
        'is_zoomed': is_zoomed,
        'pin_icon': pin_icon,
        'pin_badge': pin_badge,
        'tab_badge': ' '.join(tab_badges[:3]),
        'notify_priority': notify_priority,
        'notify_suppress': notify_suppress,
        'notify_always': notify_always,
    }
