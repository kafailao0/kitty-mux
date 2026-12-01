"""Extensible Catppuccin Mocha rounded-pill bottom tab/status bar for kitty-mux.

Built-in pills:
  - Left:  OS / workspace chip (+ optional external `get_left_pills` chips)
  - Tabs:  Two-tone rounded pills with zoom, activity, bell, and AI agent badges
  - Right: Notifications/agents (order=10), local/remote sysstat (order=20),
           plus any external `~/.config/kitty/kitty_mux.d/*.py` `get_right_pills` chips.
"""

from __future__ import annotations

from contextlib import suppress
import os
import re
import sys
from typing import Any

from kitty.fast_data_types import Screen, get_boss
from kitty.tab_bar import DrawData, ExtraData, TabBarData, as_rgb

from . import config as mux_config
from . import plugins as mux_plugins
from . import registry
from . import state as mux_state
from . import tab_bar_helper as ws_tab_helper
from . import telemetry

# Catppuccin Mocha palette
C_CRUST = as_rgb(0x11111B)
C_BASE = as_rgb(0x1E1E2E)
C_SURFACE0 = as_rgb(0x313244)
C_SURFACE1 = as_rgb(0x45475A)
C_OVERLAY0 = as_rgb(0x6C7086)
C_SUBTEXT0 = as_rgb(0xA6ADC8)
C_TEXT = as_rgb(0xCDD6F4)
C_BLUE = as_rgb(0x89B4FA)
C_PINK = as_rgb(0xF5C2E7)
C_GREEN = as_rgb(0xA6E3A1)
C_MAROON = as_rgb(0xEBA0AC)
C_TEAL = as_rgb(0x94E2D5)
C_PEACH = as_rgb(0xFAB387)
C_MAUVE = as_rgb(0xCBA6F7)
C_LAVENDER = as_rgb(0xB4BEFE)
C_YELLOW = as_rgb(0xF9E2AF)
C_RED = as_rgb(0xF38BA8)

PALETTE: dict[str, int] = {
    'crust': C_CRUST,
    'base': C_BASE,
    'surface0': C_SURFACE0,
    'surface1': C_SURFACE1,
    'overlay0': C_OVERLAY0,
    'subtext0': C_SUBTEXT0,
    'text': C_TEXT,
    'blue': C_BLUE,
    'pink': C_PINK,
    'green': C_GREEN,
    'maroon': C_MAROON,
    'teal': C_TEAL,
    'peach': C_PEACH,
    'mauve': C_MAUVE,
    'lavender': C_LAVENDER,
    'yellow': C_YELLOW,
    'red': C_RED,
}

HOST_ACCENT_PALETTE = (C_BLUE, C_PINK, C_GREEN, C_MAROON, C_TEAL, C_PEACH, C_MAUVE, C_LAVENDER)

# Rounded pill caps & Nerd Font icons
LEFT_CAP = '\ue0b6'          # 
RIGHT_CAP = '\ue0b4'         # 
ICON_REMOTE = '\U000f08c0'   # 󰣀
ICON_LOCAL_FALLBACK = '\U000f0322'  # 󰌢

REMOTE_OS_ICONS = {
    'ubuntu': '\uf31b',
    'debian': '\uf306',
    'arch': '\uf303',
    'cachyos': '\uf303',
    'endeavouros': '\uf322',
    'manjaro': '\uf312',
    'fedora': '\uf30a',
    'nixos': '\uf313',
    'alpine': '\uf300',
    'darwin': '\uf179',
    'macos': '\uf179',
    'linux': '\uf17c',
}


def _detect_local_os_icon() -> str:
    if sys.platform == 'darwin':
        return REMOTE_OS_ICONS['darwin']
    try:
        if os.path.exists('/etc/os-release'):
            os_id = ''
            id_like: list[str] = []
            with open('/etc/os-release', encoding='utf-8') as f:
                for line in f:
                    if line.startswith('ID='):
                        os_id = re.sub(r'[^a-zA-Z0-9._-]', '', line.split('=', 1)[1]).lower()
                    elif line.startswith('ID_LIKE='):
                        raw_like = line.split('=', 1)[1].strip().strip('"\'')
                        id_like = [
                            re.sub(r'[^a-zA-Z0-9._-]', '', tok).lower()
                            for tok in raw_like.split()
                            if tok
                        ]
            if os_id in REMOTE_OS_ICONS:
                return REMOTE_OS_ICONS[os_id]
            for like in id_like:
                if like in REMOTE_OS_ICONS:
                    return REMOTE_OS_ICONS[like]
    except OSError:
        pass
    if sys.platform.startswith('linux'):
        return REMOTE_OS_ICONS['linux']
    return ICON_LOCAL_FALLBACK


ICON_LOCAL = _detect_local_os_icon()


def get_cached_session_cwds(host: str) -> dict[str, str]:
    """Compatibility shim for external plugins: telemetry.py is the single source of truth (P1-3)."""
    metrics = telemetry.get_host_telemetry(host)
    if isinstance(metrics, dict) and isinstance(metrics.get('session_cwds'), dict):
        return dict(metrics['session_cwds'])
    return {}


def get_cached_session_cmds(host: str) -> dict[str, tuple[str, str]]:
    """Compatibility shim: telemetry.py is the single source of truth (P1-3)."""
    metrics = telemetry.get_host_telemetry(host)
    if isinstance(metrics, dict) and isinstance(metrics.get('session_cmds'), dict):
        return dict(metrics['session_cmds'])
    return {}

ICON_ZOOM = '\U000f004c'     # 󰁌
ICON_BELL = '\U000f009a'     # 󰂚
ICON_PREFIX = '\U000f030c'   # 󰌌
ICON_CPU = '\uf4bc'          # 
ICON_RAM = '\U000f061a'      # 󰘚
ICON_DISK = '\U000f02ca'     # 󰋊

AGENT_ICONS = {
    'running': '\u2726',      # ✦
    'idle': '\u2727',         # ✧
    'needs_input': '?',
    'done': '\u2714',         # ✔
    'error': '\u2716',        # ✖
}

_AUTO_SESSION_RE = re.compile(r'^s\d+$')
_COMPILED_PATH_PATTERNS_CACHE: tuple[tuple[str, ...], list[re.Pattern[str]]] = ((), [])


def _sb_cfg() -> dict[str, Any]:
    return (mux_config.load_config().get('statusbar') or {})


def _parse_color(spec: Any) -> int | None:
    if isinstance(spec, int):
        return spec
    if not isinstance(spec, str):
        return None
    s = spec.strip().lower()
    if s in PALETTE:
        return PALETTE[s]
    if s.startswith('#') and len(s) == 7:
        with suppress(ValueError):
            return as_rgb(int(s[1:], 16))
    return None


def _display_host(host: str) -> str:
    aliases = _sb_cfg().get('host_aliases') or {}
    if isinstance(aliases, dict) and host in aliases:
        return str(aliases[host])
    return host


def _host_accent(host: str | None) -> int:
    if not host or host == 'local':
        return C_TEAL
    colors = _sb_cfg().get('host_colors') or {}
    if isinstance(colors, dict):
        for cand in (host, _display_host(host)):
            if cand in colors:
                parsed = _parse_color(colors[cand])
                if parsed is not None:
                    return parsed
    idx = sum(ord(c) for c in host) % len(HOST_ACCENT_PALETTE)
    return HOST_ACCENT_PALETTE[idx]


def _session_accent(session_name: str | None, host: str | None) -> int:
    """Resolve the Catppuccin accent color for a workspace session (from the color pool)."""
    if session_name:
        cname = mux_state.get_or_assign_session_color(session_name)
        parsed = _parse_color(cname)
        if parsed is not None:
            return parsed
    return _host_accent(host)


def _bar_bg(draw_data: DrawData) -> int:
    # 0 = Kitty default background (preserves background_opacity & blur)
    return 0


def _path_workspace_patterns() -> list[re.Pattern[str]]:
    global _COMPILED_PATH_PATTERNS_CACHE
    raw = tuple(str(p) for p in (_sb_cfg().get('path_workspace_patterns') or ()) if p)
    if _COMPILED_PATH_PATTERNS_CACHE[0] == raw:
        return _COMPILED_PATH_PATTERNS_CACHE[1]
    compiled: list[re.Pattern[str]] = []
    for pat in raw:
        with suppress(re.error):
            compiled.append(re.compile(pat))
    _COMPILED_PATH_PATTERNS_CACHE = (raw, compiled)
    return compiled


def _workspace_or_dir(path: str | None) -> str:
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
    for rx in _path_workspace_patterns():
        m = rx.match(p)
        if m and m.lastindex:
            return m.group(1)
    home = os.path.expanduser('~').rstrip('/')
    extra_homes = {str(h).rstrip('/') for h in (_sb_cfg().get('home_dirs') or ()) if h}
    if p == home or p in extra_homes:
        return '~'
    if p.startswith('/home/') and p.count('/') == 2:
        return '~'
    return os.path.basename(p) or '/'


def _get_tab_obj(tab_id: int) -> Any:
    boss = get_boss()
    if boss is None:
        return None
    return boss.tab_for_id(tab_id)


def _active_window_for_os_window(os_window_id: int) -> Any:
    boss = get_boss()
    if boss is None:
        return None
    tm = boss.os_window_map.get(os_window_id)
    if tm is None:
        return boss.active_window
    return tm.active_window


# S-3: Per-OS-window render snapshot built ONCE at index == 1 of each draw pass so
# foreground_processes & remote context are computed once per window instead of ~8x per tab.
_DRAW_SNAPSHOTS: dict[int, dict[str, Any]] = {}


def _effective_agent_status(window: Any, snapshot: dict[str, Any] | None = None) -> str:
    """Resolve effective agent_status via shared ``telemetry.effective_agent_status`` (F-5)."""
    if window is None or getattr(window, 'destroyed', False):
        return ''
    if snapshot is not None:
        by_wid = snapshot.get('agent_status_by_wid')
        if isinstance(by_wid, dict) and window.id in by_wid:
            return by_wid[window.id]
    return telemetry.effective_agent_status(window)


def _build_os_window_snapshot(os_window_id: int) -> dict[str, Any]:
    """Compute per-OS-window metadata and per-window agent_status once per draw pass (S-3)."""
    boss = get_boss()
    tm = boss.os_window_map.get(os_window_id) if boss is not None else None
    active_tab = getattr(tm, 'active_tab', None) if tm is not None else None
    active_win = getattr(tm, 'active_window', None) if tm is not None else (getattr(boss, 'active_window', None) if boss is not None else None)
    primary_win = _primary_tab_window(active_tab) or active_win
    active_ctx = telemetry.detect_remote_context(primary_win)
    ws_meta = (
        (mux_state.get_workspace_for_window(active_win) if active_win is not None else None)
        or (mux_state.get_workspace_for_window(primary_win) if primary_win is not None else None)
        or mux_state.get_os_window_workspace(os_window_id)
    )
    chip_host = ws_meta['host'] if ws_meta else active_ctx['host']
    chip_sname = (
        (ws_meta.get('session_name') or (f"{ws_meta['host']}:{ws_meta['ws_id']}" if ws_meta.get('ws_id') else ''))
        if ws_meta
        else None
    )
    kb_mode = _active_keyboard_mode(os_window_id)
    chip_accent = (
        C_YELLOW
        if (kb_mode or (ws_meta and ws_meta.get('detached')))
        else _session_accent(chip_sname, chip_host)
    )
    all_tms: list[Any] = []
    if boss is not None:
        all_tms = [tmi for tmi in (getattr(boss, 'all_tab_managers', None) or ()) if tmi is not None]
    if tm is not None and tm not in all_tms:
        all_tms.append(tm)

    os_windows = [
        w
        for t in (getattr(tm, 'tabs', ()) if tm is not None else ())
        for w in getattr(t, 'windows', ())
        if not getattr(w, 'destroyed', False)
    ]
    all_windows: list[Any] = []
    seen_wids: set[int] = set()
    for tmi in all_tms:
        for t in getattr(tmi, 'tabs', ()) or ():
            for w in getattr(t, 'windows', ()) or ():
                if getattr(w, 'destroyed', False):
                    continue
                if w.id not in seen_wids:
                    seen_wids.add(w.id)
                    all_windows.append(w)
    agent_status_by_wid = {w.id: telemetry.effective_agent_status(w) for w in all_windows}
    snap = {
        'tm': tm,
        'all_tab_managers': all_tms,
        'active_tab': active_tab,
        'active_win': active_win,
        'primary_win': primary_win,
        'active_ctx': active_ctx,
        'ws_meta': ws_meta,
        'kb_mode': kb_mode,
        'chip_accent': chip_accent,
        'os_windows': os_windows,
        'all_windows': all_windows,
        'agent_status_by_wid': agent_status_by_wid,
    }
    _DRAW_SNAPSHOTS[os_window_id] = snap
    return snap


_SHELL_TITLE_RE = re.compile(
    r'^(?:-?(?:bash|zsh|fish|sh)|login|kitty)(?:\s+(?:/|~(?:/|$)).*)?$',
    re.IGNORECASE,
)
_USER_HOST_TITLE_RE = re.compile(r'^[^\s@]+@[^\s:]+:')
_CMD_PATH_TITLE_RE = re.compile(r'^\S+\s+(?:/|~(?:/|$))')


def _is_meaningful_app_title(title: str, local_cwd: str | None = None) -> bool:
    t = (title or '').strip()
    if not t:
        return False
    if t == '~' or t.startswith(('~/', '/')):
        return False
    if _SHELL_TITLE_RE.match(t) or _USER_HOST_TITLE_RE.match(t) or _CMD_PATH_TITLE_RE.match(t):
        return False
    if local_cwd and t in (local_cwd, _workspace_or_dir(local_cwd)):
        return False
    return True


def _in_shpool_attach_grace(window: Any) -> bool:
    return bool(telemetry.is_window_in_shpool_attach_grace(window))


_PIN_TITLE_COUNT_RE = re.compile(r'(?:·|\()([1-9][0-9]*[a-z]*|0m|now)\)?$')
_VCS_UNRESOLVED_RE = re.compile(r'\uf0e5\s*([0-9]+)')
_VCS_SUBMIT_RE = re.compile(r'\uf427\s*([0-9]+)')


def _extract_pane_pin_badge(window: Any, tab_obj: Any = None, tab_title: str = '') -> str:
    """Return pane `pin_badge`, with unified title-badge fallback gated on `pin_icon` (P0-3 / P2-1)."""
    uv_w = getattr(window, 'user_vars', None) or {}
    pb = (uv_w.get('pin_badge') or '').strip()
    if pb:
        return pb
    if not (uv_w.get('pin_icon') or '').strip():
        return ''
    cands = [
        (getattr(window, 'title', '') or '').strip(),
        (getattr(tab_obj, 'name', '') or '').strip() if tab_obj is not None else '',
        (tab_title or '').strip(),
        (getattr(tab_obj, 'title', '') or '').strip() if tab_obj is not None else '',
    ]
    for raw_t in cands:
        if not raw_t:
            continue
        m_cnt = _PIN_TITLE_COUNT_RE.search(raw_t)
        if m_cnt:
            return m_cnt.group(1)
    return ''


def _primary_tab_window(tab_obj: Any) -> Any:
    """Return the primary pane for a tab's label/host/cwd, preferring managed session panes over auxiliary splits."""
    if tab_obj is None:
        return None
    live_ws = [w for w in getattr(tab_obj, 'windows', ()) if not getattr(w, 'destroyed', False)]
    if not live_ws:
        return getattr(tab_obj, 'active_window', None)
    aw = getattr(tab_obj, 'active_window', None)
    if aw is not None and not getattr(aw, 'destroyed', False):
        uv_a = getattr(aw, 'user_vars', None) or {}
        if not registry.is_aux_window(aw):
            if uv_a.get('shpool_session'):
                return aw
            has_managed_sibling = any(
                not registry.is_aux_window(w)
                and bool((getattr(w, 'user_vars', None) or {}).get('shpool_session'))
                for w in live_ws
                if w is not aw
            )
            if not has_managed_sibling:
                return aw
    for w in live_ws:
        uv_w = getattr(w, 'user_vars', None) or {}
        if registry.is_aux_window(w):
            continue
        if uv_w.get('shpool_session'):
            return w
    for w in live_ws:
        uv_w = getattr(w, 'user_vars', None) or {}
        if registry.is_aux_window(w):
            continue
        if uv_w.get('remote_cwd') or uv_w.get('shpool_ws_id'):
            return w
    for w in live_ws:
        if not registry.is_aux_window(w):
            return w
    return aw or live_ws[0]


def _tab_summary(tab: TabBarData, snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    tab_obj = _get_tab_obj(tab.tab_id)
    active_win = _primary_tab_window(tab_obj)
    ctx = telemetry.detect_remote_context(active_win)

    agent_icons: list[str] = []
    has_alert_agent = False
    has_unread_notif = False
    has_bell = False
    has_pin_alert = False
    pin_icon = ''
    pin_badge = ''
    tab_badges: list[str] = []
    has_high = False
    has_low = False
    has_none = False
    notify_priority = ''
    notify_suppress = False
    if tab_obj is not None:
        raw_tab_t = (tab.title or '').strip()
        for w in tab_obj.windows:
            if getattr(w, 'destroyed', False):
                continue
            uv_w = getattr(w, 'user_vars', None) or {}
            pi_w = (uv_w.get('pin_icon') or '').strip()
            if not pin_icon and pi_w:
                pin_icon = pi_w
            pb_w = (uv_w.get('pin_badge') or '').strip()
            if pb_w and (not pin_badge or (pb_w in ('0m', 'now') and pin_badge not in ('0m', 'now'))):
                pin_badge = pb_w
            tb = (uv_w.get('tab_badge') or '').strip()
            if tb and tb not in tab_badges:
                tab_badges.append(tb)
            np = (uv_w.get('notify_priority') or '').strip().lower()
            if np == 'high':
                has_high = True
            elif np == 'low':
                has_low = True
            elif np == 'none':
                has_none = True
            if (uv_w.get('notify_suppress') or '').strip() == '1':
                notify_suppress = True

            # P1-3 / S-3: Pure read-only rendering using cached per-pass agent_status snapshot.
            st = _effective_agent_status(w, snapshot)
            if _in_shpool_attach_grace(w):
                eff_st = 'idle' if st in ('done', 'error') else st
                if eff_st in AGENT_ICONS:
                    agent_icons.append(AGENT_ICONS[eff_st])
                if np != 'none' and _extract_pane_pin_badge(w, tab_obj=tab_obj, tab_title=raw_tab_t) in ('0m', 'now'):
                    has_pin_alert = True
                continue
            if st in AGENT_ICONS:
                agent_icons.append(AGENT_ICONS[st])
            # P1-2: notify_priority='none' excludes pane from bells/notifs/alert agents without dimming.
            if np == 'none':
                continue
            if _extract_pane_pin_badge(w, tab_obj=tab_obj, tab_title=raw_tab_t) in ('0m', 'now'):
                has_pin_alert = True
            if st in ('done', 'needs_input', 'error'):
                has_alert_agent = True
            if st != 'running':
                if getattr(w, 'needs_attention', False):
                    has_bell = True
                if telemetry.get_notification(w.id) is not None:
                    has_unread_notif = True
        notify_priority = 'high' if has_high else ('low' if has_low else ('none' if has_none else ''))
    else:
        has_bell = bool(tab.needs_attention)

    is_zoomed = tab.layout_name == 'stack' and tab.num_windows > 1

    explicit_name = (getattr(tab_obj, 'name', '') or '').strip() if tab_obj is not None else ''
    script_tab_name = ''
    if not explicit_name and active_win is not None:
        uv_active = getattr(active_win, 'user_vars', None) or {}
        script_tab_name = (uv_active.get('tab_name') or '').strip()

    if explicit_name:
        label = explicit_name
    elif script_tab_name:
        label = script_tab_name
    elif ctx['host']:
        short_host = _display_host(ctx['host'])
        sess = (ctx['session'] or '').strip()
        remote_cwd = _resolve_remote_session_cwd(ctx['host'], sess) if sess else None
        if not remote_cwd:
            remote_cwd = ctx['cwd']
        if not remote_cwd and telemetry.is_local_host(ctx['host']) and active_win is not None:
            with suppress(Exception):
                remote_cwd = getattr(active_win, 'cwd_of_child', None)
        ws = _workspace_or_dir(remote_cwd)
        uv_active = (getattr(active_win, 'user_vars', None) or {}) if active_win is not None else {}
        is_ws_pane = bool(uv_active.get('shpool_ws_id') or sess.startswith(('kmux_', 'ws_')))
        raw_tab_title = (tab.title or '').strip()
        if is_ws_pane:
            if not sess and _is_meaningful_app_title(raw_tab_title, remote_cwd):
                label = raw_tab_title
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
        local_cwd: str | None = None
        if active_win is not None:
            with suppress(Exception):
                local_cwd = getattr(active_win, 'cwd_of_child', None)
        if not local_cwd:
            local_cwd = ctx['cwd']
        raw_title = (tab.title or '').strip()
        if _is_meaningful_app_title(raw_title, local_cwd):
            label = raw_title
        else:
            label = _workspace_or_dir(local_cwd)
            if not label:
                if raw_title.startswith('/') or raw_title.startswith('~/') or raw_title == '~':
                    raw_title = _workspace_or_dir(raw_title.split(':', 1)[0].strip())
                label = raw_title or 'local'

    if pin_icon and not pin_badge:
        raw_t = (getattr(tab_obj, 'name', '') or tab.title or '').strip()
        m_cnt = _PIN_TITLE_COUNT_RE.search(raw_t)
        if m_cnt:
            pin_badge = m_cnt.group(1)
            if pin_badge in ('0m', 'now') and notify_priority != 'none':
                has_pin_alert = True

    os_icon = _remote_host_icon(active_win, ctx['host']) if ctx['host'] else ''

    return {
        'host': ctx['host'],
        'session': ctx['session'],
        'os_icon': os_icon,
        'label': label,
        'agent_icons': ''.join(agent_icons[:3]),
        'has_alert_agent': has_alert_agent,
        'has_unread_notif': has_unread_notif,
        'has_bell': has_bell,
        'has_pin_alert': has_pin_alert,
        'is_zoomed': is_zoomed,
        'pin_icon': pin_icon,
        'pin_badge': pin_badge,
        'tab_badge': ' '.join(tab_badges[:3]),
        'notify_priority': notify_priority,
        'notify_suppress': notify_suppress,
    }


def _draw_seg(screen: Screen, text: str, fg: int, bg: int, bold: bool = False) -> None:
    screen.cursor.fg = fg
    screen.cursor.bg = bg
    screen.cursor.bold = bold
    screen.cursor.italic = False
    screen.draw(text)


def _draw_solid_pill(
    screen: Screen,
    bar_bg: int,
    segments: list[tuple[str, int, bool]],
    pill_bg: int,
) -> None:
    """Draw a single-color rounded pill: <segments...>."""
    _draw_seg(screen, LEFT_CAP, pill_bg, bar_bg, bold=False)
    for text, fg, bold in segments:
        _draw_seg(screen, text, fg, pill_bg, bold=bold)
    _draw_seg(screen, RIGHT_CAP, pill_bg, bar_bg, bold=False)


def _draw_twotone_pill(
    screen: Screen,
    bar_bg: int,
    left_text: str,
    left_fg: int,
    left_bg: int,
    right_segments: list[tuple[str, int, bool]],
    right_bg: int,
    left_bold: bool = False,
) -> None:
    _draw_seg(screen, LEFT_CAP, left_bg, bar_bg, bold=False)
    _draw_seg(screen, left_text, left_fg, left_bg, bold=left_bold)
    for text, fg, bold in right_segments:
        _draw_seg(screen, text, fg, right_bg, bold=bold)
    _draw_seg(screen, RIGHT_CAP, right_bg, bar_bg, bold=False)


def _resolve_remote_session_cwd(host: str, session: str) -> str | None:
    """Read remote session CWD exclusively from telemetry.py (no ad-hoc SSH probe threads, P1-3)."""
    metrics = telemetry.get_host_telemetry(host)
    if metrics and isinstance(metrics.get('session_cwds'), dict):
        found = metrics['session_cwds'].get(session)
        if found:
            return found
    return None


def _remote_host_icon(win: Any, host: str) -> str:
    if host == 'local':
        return ICON_LOCAL
    uv = (getattr(win, 'user_vars', None) or {}) if win is not None else {}
    os_id = (uv.get('remote_os') or '').strip().lower()
    if not os_id:
        metrics = telemetry.get_host_telemetry(host)
        if metrics:
            os_id = (metrics.get('os_id') or '').strip().lower()
    if os_id:
        if os_id in REMOTE_OS_ICONS:
            return REMOTE_OS_ICONS[os_id]
        for key, icon in REMOTE_OS_ICONS.items():
            if key in os_id:
                return icon
    return ICON_REMOTE


def _active_keyboard_mode(os_window_id: int) -> str:
    """Return active Kitty keyboard mode name (e.g. 'prefix', 'resize', 'move_pane') for the focused OS window."""
    boss = get_boss()
    if boss is None:
        return ''
    active_tm = getattr(boss, 'active_tab_manager', None)
    if active_tm is None or getattr(active_tm, 'os_window_id', None) != os_window_id:
        return ''
    mappings = getattr(boss, 'mappings', None)
    return (getattr(mappings, 'current_keyboard_mode_name', '') or '').strip()


def _tab_has_unmuted_alert(tab_obj: Any, snapshot: dict[str, Any] | None = None) -> bool:
    """Return True if `tab_obj` has any active unmuted alert (used for hidden-session chip indicator, P2-4)."""
    if tab_obj is None:
        return False
    live_ws = [w for w in (getattr(tab_obj, 'windows', ()) or ()) if not getattr(w, 'destroyed', False)]
    if not live_ws:
        return False
    if any(((getattr(w, 'user_vars', None) or {}).get('notify_suppress') or '').strip() == '1' for w in live_ws):
        return False
    for w in live_ws:
        uv_w = getattr(w, 'user_vars', None) or {}
        np = (uv_w.get('notify_priority') or '').strip().lower()
        if np == 'none':
            continue
        if np == 'high' or _extract_pane_pin_badge(w, tab_obj=tab_obj) in ('0m', 'now'):
            return True
        if _in_shpool_attach_grace(w):
            continue
        st = _effective_agent_status(w, snapshot)
        if st in ('done', 'needs_input', 'error'):
            return True
        if st != 'running' and (
            getattr(w, 'needs_attention', False) or telemetry.get_notification(w.id) is not None
        ):
            return True
    return False


def _count_hidden_session_alerts(os_window_id: int, snapshot: dict[str, Any] | None) -> int:
    """Count distinct hidden workspaces/sessions in `os_window_id` that currently have active alerts (P2-4)."""
    if not snapshot:
        return 0
    tm = snapshot.get('tm')
    if tm is None:
        return 0
    ws_list = mux_state.get_workspaces_in_os_window(os_window_id)
    ws_snames = {m['session_name'] for m in ws_list if m.get('session_name')}
    cur_tab = snapshot.get('active_tab')
    cur_key = (
        mux_state.canonical_session_key(mux_state.tab_session_name(cur_tab), ws_snames)
        if cur_tab is not None
        else '__local__'
    )
    alert_sessions: set[str] = set()
    for t in getattr(tm, 'tabs', ()) or ():
        t_key = mux_state.canonical_session_key(mux_state.tab_session_name(t), ws_snames)
        if t_key == cur_key or t_key in alert_sessions:
            continue
        if _tab_has_unmuted_alert(t, snapshot):
            alert_sessions.add(t_key)
    return len(alert_sessions)


def _build_left_workspace_pill(
    os_window_id: int,
    win: Any,
    ctx: dict[str, str | None],
    kb_mode: str = '',
    *,
    hidden_alerts: int = 0,
) -> tuple[list[tuple[str, int, bool]], int]:
    chip = ws_tab_helper.get_workspace_chip_info(os_window_id, active_win=win, active_ctx=ctx)
    alert_suffix = ''
    if int(chip.get('session_count') or 1) > 1 and hidden_alerts > 0:
        alert_suffix = f' {ICON_BELL}{hidden_alerts}' if hidden_alerts > 1 else f' {ICON_BELL}'
    if chip['is_workspace']:
        host = chip['host']
        short_host = _display_host(host)
        icon = _remote_host_icon(win, host)
        ws_name = (chip['ws_name'] or chip['ws_id'] or '').strip()
        scount = int(chip.get('session_count') or 1)
        sidx = int(chip.get('session_index') or 1)
        if scount > 1:
            if scount <= 4:
                dots = ''.join('•' if i == sidx else '◦' for i in range(1, scount + 1))
                count_suffix = f' {dots}{alert_suffix}'
            else:
                count_suffix = f' ·{scount}{alert_suffix}'
        else:
            count_suffix = ''
        if chip['detached']:
            chip_text = (
                f'{icon} {short_host}:{ws_name} (detached){count_suffix}'
                if ws_name
                else f'{icon} {short_host} (detached){count_suffix}'
            )
            return ([(chip_text, C_CRUST, True)], C_YELLOW)
        chip_text = (
            f'{icon} {short_host}:{ws_name}{count_suffix}'
            if ws_name
            else f'{icon} {short_host}{count_suffix}'
        )
        bg = C_YELLOW if kb_mode else _session_accent(chip.get('session_name'), host)
        return ([(chip_text, C_CRUST, True)], bg)

    host = chip['host']
    accent = C_YELLOW if kb_mode else _host_accent(host)
    scount = int(chip.get('session_count') or 1)
    sidx = int(chip.get('session_index') or 1)
    if scount > 1:
        if scount <= 4:
            dots = ''.join('•' if i == sidx else '◦' for i in range(1, scount + 1))
            count_suffix = f' {dots}{alert_suffix}'
        else:
            count_suffix = f' ·{scount}{alert_suffix}'
    else:
        count_suffix = ''
    if host:
        short_host = _display_host(host)
        icon = _remote_host_icon(win, host)
        sess = (ctx['session'] or '').strip()
        if sess and not ws_tab_helper.is_workspace_session_name(sess):
            chip_text = f'{icon} {short_host}:{sess}{count_suffix}'
        else:
            chip_text = f'{icon} {short_host}{count_suffix}'
    else:
        chip_text = f'{ICON_LOCAL} local{count_suffix}'
    return ([(chip_text, C_CRUST, True)], accent)


def _metric_style(pct: int | None) -> tuple[int, bool]:
    if pct is None:
        return (C_SUBTEXT0, False)
    if pct >= 90:
        return (C_RED, True)
    if pct >= 75:
        return (C_YELLOW, True)
    return (C_TEXT, False)


def _plugin_context(
    os_window_id: int,
    active_win: Any,
    remote_host: str | None,
    metrics: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        'os_window_id': os_window_id,
        'active_window': active_win,
        'remote_host': remote_host,
        'is_local': (not remote_host or telemetry.is_local_host(remote_host)),
        'telemetry': metrics,
        'palette': PALETTE,
        'config': mux_config.load_config(),
        'helpers': {
            'as_rgb': as_rgb,
            'ssh_bin': telemetry.SSH_BIN,
            'is_control_master_alive': telemetry.is_control_master_alive,
        },
    }


def _build_sysstat_pill(metrics: dict[str, Any] | None) -> tuple[list[tuple[str, int, bool]], int]:
    """Render CPU/RAM/Disk pill; dim last-good metrics when ``not metrics.get('ok')`` (F-5)."""
    if not metrics:
        return ([(f'{ICON_CPU} …', C_SUBTEXT0, False)], C_SURFACE1)
    is_fresh = bool(metrics.get('ok'))
    cpu_pct = metrics.get('cpu_pct')
    ram_pct = metrics.get('ram_pct')
    disk_pct = metrics.get('disk_pct')
    c_fg, c_bold = _metric_style(cpu_pct) if is_fresh else (C_SUBTEXT0, False)
    r_fg, r_bold = _metric_style(ram_pct) if is_fresh else (C_SUBTEXT0, False)
    d_fg, d_bold = _metric_style(disk_pct) if is_fresh else (C_SUBTEXT0, False)

    segs: list[tuple[str, int, bool]] = []
    if cpu_pct is not None:
        segs.append((f'{ICON_CPU} {cpu_pct}%', c_fg, c_bold))
    if ram_pct is not None:
        if segs:
            segs.append((' ', C_SUBTEXT0 if not is_fresh else C_TEXT, False))
        segs.append((f'{ICON_RAM} {ram_pct}%', r_fg, r_bold))
    if disk_pct is not None:
        if segs:
            segs.append((' ', C_SUBTEXT0 if not is_fresh else C_TEXT, False))
        segs.append((f'{ICON_DISK} {disk_pct}%', d_fg, d_bold))
    if not segs:
        return ([(f'{ICON_CPU} …', C_SUBTEXT0, False)], C_SURFACE1)
    return (segs, C_SURFACE1)


def _plugin_evict_rank(order: int) -> int:
    """Eviction rank for external right-tray pills (lower drops first; always < notify=100 & kb_mode=200)."""
    if order < 20:
        return 20  # e.g. quota (order=15) drops right after sysstat (10)
    if order < 35:
        return 30  # e.g. dev_services (order=30)
    return 40      # e.g. auth/gcert (order=40)


def _build_right_pills_with_meta(
    os_window_id: int,
    snapshot: dict[str, Any] | None = None,
) -> list[tuple[int, int, int, list[tuple[str, int, bool]], int]]:
    """Build right-aligned pills with `(order, seq, evict_rank, segments, bg)` (P0-2 / P0-3 / P1-1 / P1-3)."""
    ordered_pills: list[tuple[int, int, int, list[tuple[str, int, bool]], int]] = []
    seq = 0
    snap = snapshot or _DRAW_SNAPSHOTS.get(os_window_id) or _build_os_window_snapshot(os_window_id)

    # 0. Active keyboard mode indicator (order=5, evict_rank=200 — kept last on narrow bars)
    kb_mode = snap['kb_mode']
    if kb_mode:
        if kb_mode == 'prefix':
            mode_text = f'{ICON_PREFIX}'
        elif kb_mode == 'move_pane':
            mode_text = f'{ICON_PREFIX} move'
        else:
            mode_text = f'{ICON_PREFIX} {kb_mode}'
        ordered_pills.append((5, seq, 200, [(mode_text, C_CRUST, True)], C_YELLOW))
        seq += 1

    # 1. Global notification / agent / VCS summary pill across ALL OS windows (order=10, evict_rank=100)
    all_tms = snap.get('all_tab_managers')
    if all_tms is None:
        boss = get_boss()
        boss_tms = list(getattr(boss, 'all_tab_managers', None) or ()) if boss is not None else []
        if boss_tms:
            all_tms = [tmi for tmi in boss_tms if tmi is not None]
            tm_snap = snap.get('tm')
            if tm_snap is not None and tm_snap not in all_tms:
                all_tms.append(tm_snap)
        else:
            tm_snap = snap.get('tm')
            all_tms = [tm_snap] if tm_snap is not None else []

    # P1-3: Per-pane focused set (only the actively focused pane in the focused OS window).
    focused_win_ids: set[int] = set()
    for tmi in all_tms:
        aw = getattr(tmi, 'active_window', None)
        if aw is not None and not getattr(aw, 'destroyed', False) and getattr(aw, 'is_focused', False):
            focused_win_ids.add(aw.id)
    active_win = snap.get('active_win')
    if not focused_win_ids and active_win is not None and not getattr(active_win, 'destroyed', False) and getattr(active_win, 'is_focused', False):
        focused_win_ids.add(active_win.id)

    all_window_entries: list[tuple[Any, Any]] = []
    seen_wids: set[int] = set()
    muted_win_ids: set[int] = set()
    for tmi in all_tms:
        for t in getattr(tmi, 'tabs', ()) or ():
            t_wins = [w for w in (getattr(t, 'windows', ()) or ()) if not getattr(w, 'destroyed', False)]
            tab_muted = any(
                ((getattr(w, 'user_vars', None) or {}).get('notify_suppress') or '').strip() == '1'
                for w in t_wins
            )
            for w in t_wins:
                if tab_muted:
                    muted_win_ids.add(w.id)
                uv_w = getattr(w, 'user_vars', None) or {}
                if (
                    (uv_w.get('notify_suppress') or '').strip() == '1'
                    or (uv_w.get('notify_priority') or '').strip().lower() == 'none'
                ):
                    muted_win_ids.add(w.id)
                if w.id not in seen_wids:
                    seen_wids.add(w.id)
                    all_window_entries.append((t, w))

    # Fallback for callers passing a synthetic snapshot with only `os_windows` and no `tm.tabs`.
    if not all_window_entries:
        for w in snap.get('os_windows') or ():
            if getattr(w, 'destroyed', False) or w.id in seen_wids:
                continue
            seen_wids.add(w.id)
            uv_w = getattr(w, 'user_vars', None) or {}
            if (
                (uv_w.get('notify_suppress') or '').strip() == '1'
                or (uv_w.get('notify_priority') or '').strip().lower() == 'none'
            ):
                muted_win_ids.add(w.id)
            all_window_entries.append((None, w))

    all_win_ids = {w.id for _, w in all_window_entries}
    suppressed_win_ids: set[int] = set(muted_win_ids)
    high_alert_win_ids: set[int] = set()
    running = done = blocked = unfocused_blocked = errors = unfocused_errors = bells = 0
    vcs_unresolved = vcs_submit = 0

    for t_obj, w in all_window_entries:
        if w.id in muted_win_ids:
            continue
        uv_w = getattr(w, 'user_vars', None) or {}
        # P0-3: Parse VCS unresolved (\uf0e5N) and submit (\uf427N) counts from tab_badge (normal grey pill).
        tbadge = (uv_w.get('tab_badge') or '').strip()
        if tbadge:
            for m_u in _VCS_UNRESOLVED_RE.finditer(tbadge):
                vcs_unresolved += int(m_u.group(1))
            for m_s in _VCS_SUBMIT_RE.finditer(tbadge):
                vcs_submit += int(m_s.group(1))
        # P0-3: Count notify_priority='high' and pin_badge in ('0m', 'now') (with pinned title fallback).
        nprio = (uv_w.get('notify_priority') or '').strip().lower()
        pbadge = _extract_pane_pin_badge(w, tab_obj=t_obj)
        if nprio == 'high' or pbadge in ('0m', 'now'):
            high_alert_win_ids.add(w.id)

        st = _effective_agent_status(w, snap)
        if _in_shpool_attach_grace(w):
            suppressed_win_ids.add(w.id)
            if st == 'running':
                running += 1
            continue
        if st == 'running':
            running += 1
            suppressed_win_ids.add(w.id)
        elif st == 'done':
            done += 1
        elif st == 'needs_input':
            blocked += 1
            if w.id not in focused_win_ids:
                unfocused_blocked += 1
        elif st == 'error':
            errors += 1
            if w.id not in focused_win_ids:
                unfocused_errors += 1
        if st != 'running' and getattr(w, 'needs_attention', False):
            bells += 1

    notifs = {
        wid: info
        for wid, info in telemetry.get_all_notifications().items()
        if wid in all_win_ids and wid not in suppressed_win_ids
    }
    alert_win_ids: set[int] = set(notifs.keys()) | high_alert_win_ids
    for _, w in all_window_entries:
        if (
            w.id not in suppressed_win_ids
            and _effective_agent_status(w, snap) != 'running'
            and getattr(w, 'needs_attention', False)
        ):
            alert_win_ids.add(w.id)

    notify_parts: list[str] = []
    if running > 0:
        notify_parts.append(f'\u2726{running}')
    if done > 0:
        notify_parts.append(f'\u2714{done}')
    if blocked > 0:
        notify_parts.append(f'?{blocked}')
    if errors > 0:
        notify_parts.append(f'\u2716{errors}')
    if vcs_unresolved > 0:
        notify_parts.append(f'\uf0e5{vcs_unresolved}')
    if vcs_submit > 0:
        notify_parts.append(f'\uf427{vcs_submit}')

    alert_count = len(alert_win_ids)
    has_alert = (
        done > 0
        or unfocused_blocked > 0
        or unfocused_errors > 0
        or alert_count > 0
        or bells > 0
    )
    pill_text = (
        f'{ICON_BELL} {" ".join(notify_parts)}'
        if notify_parts
        else (f'{ICON_BELL} {alert_count}' if alert_count > 0 else None)
    )
    if pill_text is not None:
        if has_alert:
            ordered_pills.append((10, seq, 100, [(pill_text, C_CRUST, True)], C_YELLOW))
        else:
            ordered_pills.append((10, seq, 100, [(pill_text, C_TEXT, False)], C_SURFACE1))
        seq += 1

    win = active_win
    remote_host = snap['active_ctx']['host']

    # 2. System Telemetry pill (order=20, evict_rank=10 — dropped first on narrow bars)
    metrics: dict[str, Any] | None = None
    if mux_config.feature_enabled('telemetry', True):
        telemetry.ensure_poller_started()
        metrics = telemetry.get_host_telemetry(remote_host)
        sys_segs, sys_bg = _build_sysstat_pill(metrics)
        ordered_pills.append((20, seq, 10, sys_segs, sys_bg))
        seq += 1

    # 3. External plugin right-tray pills (~/.config/kitty/kitty_mux.d/*.py)
    pctx = _plugin_context(os_window_id, win, remote_host, metrics)
    for order, segs, bg in mux_plugins.collect_pills('get_right_pills', pctx):
        ordered_pills.append((order, seq, _plugin_evict_rank(order), segs, bg))
        seq += 1

    ordered_pills.sort(key=lambda item: (item[0], item[1]))
    return ordered_pills


def _build_right_pills(os_window_id: int, snapshot: dict[str, Any] | None = None) -> list[tuple[list[tuple[str, int, bool]], int]]:
    """Build right-aligned pills sorted by order: built-in notify(10), sysstat(20) + plugins."""
    return [(segs, bg) for _, _, _, segs, bg in _build_right_pills_with_meta(os_window_id, snapshot=snapshot)]


def _pill_width(segments: list[tuple[str, int, bool]]) -> int:
    return 2 + sum(len(text) for text, _, _ in segments)


def _fit_right_pills(
    entries: list[tuple[int, int, int, list[tuple[str, int, bool]], int]],
    avail_cols: int,
) -> list[tuple[list[tuple[str, int, bool]], int]]:
    """Evict lowest-priority right pills first so `notify` and `kb_mode` survive narrow bars (P1-1)."""
    kept = list(entries)
    while kept:
        total_w = sum(_pill_width(segs) for _, _, _, segs, _ in kept) + max(0, len(kept) - 1)
        if total_w < avail_cols:
            break
        drop_idx = min(range(len(kept)), key=lambda i: (kept[i][2], kept[i][0], kept[i][1]))
        kept.pop(drop_idx)
    return [(segs, bg) for _, _, _, segs, bg in kept]


def _draw_right_tray(screen: Screen, bar_bg: int, tab_end: int, os_window_id: int, snapshot: dict[str, Any] | None = None) -> None:
    entries = _build_right_pills_with_meta(os_window_id, snapshot=snapshot)
    if not entries:
        return

    pills = _fit_right_pills(entries, screen.columns - (tab_end + 1))
    if not pills:
        return

    total_w = sum(_pill_width(segs) for segs, _ in pills) + max(0, len(pills) - 1)
    start_x = max(tab_end + 1, screen.columns - total_w)

    gap = start_x - screen.cursor.x
    if gap > 0:
        _draw_seg(screen, ' ' * gap, C_TEXT, bar_bg)

    for idx, (segs, bg) in enumerate(pills):
        if idx > 0:
            _draw_seg(screen, ' ', C_TEXT, bar_bg)
        _draw_solid_pill(screen, bar_bg, segs, bg)


def _draw_left_chips(screen: Screen, bar_bg: int, os_window_id: int, snap: dict[str, Any]) -> None:
    hidden_alerts = _count_hidden_session_alerts(os_window_id, snap)
    left_segs, left_bg = _build_left_workspace_pill(
        os_window_id,
        snap['primary_win'],
        snap['active_ctx'],
        kb_mode=snap['kb_mode'],
        hidden_alerts=hidden_alerts,
    )
    _draw_solid_pill(screen, bar_bg, left_segs, left_bg)
    _draw_seg(screen, ' ', C_TEXT, bar_bg)
    host = snap['active_ctx']['host']
    metrics = telemetry.get_host_telemetry(host) if mux_config.feature_enabled('telemetry', True) else None
    pctx = _plugin_context(os_window_id, snap['active_win'], host, metrics)
    left_ext = sorted(mux_plugins.collect_pills('get_left_pills', pctx), key=lambda item: item[0])
    for _order, segs, bg in left_ext:
        _draw_solid_pill(screen, bar_bg, segs, bg)
        _draw_seg(screen, ' ', C_TEXT, bar_bg)


def _draw_single_tab_pill(
    screen: Screen,
    bar_bg: int,
    tab: TabBarData,
    index: int,
    max_tab_length: int,
    info: dict[str, Any],
    *,
    kb_mode: str,
    chip_accent: int,
) -> None:
    label = info['label']
    pin_icon = info.get('pin_icon') or ''
    pin_badge = info.get('pin_badge') or ''
    tab_badge = info.get('tab_badge') or ''
    notify_priority = info.get('notify_priority') or ''
    notify_suppress = bool(info.get('notify_suppress'))

    extra_bits: list[str] = []
    if tab_badge:
        extra_bits.append(tab_badge)
    if info['is_zoomed']:
        extra_bits.append(ICON_ZOOM)

    has_pin_alert = (
        bool(info.get('has_pin_alert'))
        if 'has_pin_alert' in info
        else (bool(pin_icon) and pin_badge in ('0m', 'now') and notify_priority != 'none')
    )
    raw_alert = (
        info['has_bell']
        or info['has_alert_agent']
        or info['has_unread_notif']
        or notify_priority == 'high'
        or has_pin_alert
    )
    is_alert = (not tab.is_active) and (not notify_suppress) and raw_alert
    if (
        not pin_icon
        and not tab.is_active
        and tab.has_activity_since_last_focus
        and not raw_alert
        and not notify_suppress
        and notify_priority != 'none'
    ):
        extra_bits.append('●')

    extra = (' ' + ' '.join(extra_bits)) if extra_bits else ''
    suffix = f"{info['agent_icons']}{extra}"

    if pin_icon:
        if pin_badge:
            pin_text = f'{pin_icon} {pin_badge}{suffix}'
        elif suffix:
            pin_text = f'{pin_icon}{suffix}' if suffix.startswith(' ') else f'{pin_icon} {suffix}'
        else:
            pin_text = f'{pin_icon} '
        if tab.is_active:
            if kb_mode:
                pin_bg = C_YELLOW
            elif notify_suppress:
                pin_bg = C_OVERLAY0
            elif notify_priority in ('low', 'high'):
                pin_bg = C_PEACH
            else:
                pin_bg = chip_accent
            _draw_solid_pill(screen, bar_bg, [(pin_text, C_CRUST, True)], pin_bg)
        elif is_alert:
            _draw_solid_pill(screen, bar_bg, [(pin_text, C_CRUST, True)], C_YELLOW)
        else:
            pin_fg = C_OVERLAY0 if notify_suppress else (C_YELLOW if notify_priority in ('low', 'high') else C_SUBTEXT0)
            _draw_solid_pill(screen, bar_bg, [(pin_text, pin_fg, False)], C_SURFACE1)
        return

    budget = max(5, max_tab_length - len(str(index)) - len(suffix) - 5)
    if len(label) > budget:
        label = label[: max(1, budget - 1)] + '…'

    if tab.is_active:
        act_fg = C_OVERLAY0 if notify_suppress else (C_YELLOW if notify_priority in ('low', 'high') else C_TEXT)
        _draw_twotone_pill(
            screen,
            bar_bg,
            left_text=f'{index} ',
            left_fg=C_CRUST,
            left_bg=chip_accent,
            right_segments=[(f' {label}{suffix} ', act_fg, False)],
            right_bg=C_SURFACE1,
            left_bold=True,
        )
    elif is_alert:
        _draw_solid_pill(
            screen,
            bar_bg,
            [(f'{index}', C_CRUST, True), (f' {label}{suffix} ', C_CRUST, False)],
            C_YELLOW,
        )
    else:
        norm_fg = C_OVERLAY0 if notify_suppress else (C_YELLOW if notify_priority in ('low', 'high') else C_SUBTEXT0)
        _draw_twotone_pill(
            screen,
            bar_bg,
            left_text=f'{index} ',
            left_fg=norm_fg,
            left_bg=C_SURFACE1,
            right_segments=[(f' {label}{suffix} ', norm_fg, False)],
            right_bg=C_SURFACE0,
            left_bold=False,
        )


def draw_tab(
    draw_data: DrawData,
    screen: Screen,
    tab: TabBarData,
    before: int,
    max_tab_length: int,
    index: int,
    is_last: bool,
    extra_data: ExtraData,
) -> int:
    # P1-3 / S-3: Pure read-only render path with per-pass OS-window snapshot cache.
    bar_bg = _bar_bg(draw_data)
    os_wid = draw_data.os_window_id
    snap = _build_os_window_snapshot(os_wid) if index == 1 else (_DRAW_SNAPSHOTS.get(os_wid) or _build_os_window_snapshot(os_wid))

    if index == 1:
        _draw_left_chips(screen, bar_bg, os_wid, snap)

    info = _tab_summary(tab, snapshot=snap)
    _draw_single_tab_pill(
        screen,
        bar_bg,
        tab,
        index,
        max_tab_length,
        info,
        kb_mode=snap['kb_mode'],
        chip_accent=snap['chip_accent'],
    )
    _draw_seg(screen, ' ', C_TEXT, bar_bg)
    tab_end = screen.cursor.x

    if is_last and not extra_data.for_layout:
        _draw_right_tray(screen, bar_bg, tab_end, os_wid, snapshot=snap)
        _DRAW_SNAPSHOTS.pop(os_wid, None)

    return tab_end
