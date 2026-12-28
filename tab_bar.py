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
import time
from typing import Any

from kitty.fast_data_types import Screen, get_boss
from kitty.tab_bar import DrawData, ExtraData, TabBarData, as_rgb

from . import config as mux_config
from . import plugins as mux_plugins
from . import registry
from . import ssh_util
from . import state as mux_state
from . import tab_bar_helper as ws_tab_helper
from . import tab_model
from . import telemetry
from . import theme as mux_theme
from . import tui_term

# Catppuccin palette (updated dynamically between Mocha and Latte via sync_theme)
C_CRUST = as_rgb(0x11111B)
C_BASE = as_rgb(0x1E1E2E)
C_SURFACE0 = as_rgb(0x313244)
C_SURFACE1 = as_rgb(0x45475A)
C_OVERLAY0 = as_rgb(0x6C7086)
C_SUBTEXT0 = as_rgb(0xA6ADC8)
C_TEXT = as_rgb(0xCDD6F4)
C_BLUE = as_rgb(0x89B4FA)
C_SAPPHIRE = as_rgb(0x74C7EC)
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
    'sapphire': C_SAPPHIRE,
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
_THEME_CACHE: list[Any] = []
_ACTIVE_THEME: str = mux_theme.DARK
# Transient status pill: (text, palette_color_key, expires_mono, generation)
_TRANSIENT_PILL: tuple[str, str, float, int] | None = None
_TRANSIENT_PILL_TIMER_ID: int | None = None
_TRANSIENT_PILL_GEN: int = 0


def _clear_transient_pill(gen: int | None = None) -> bool:
    global _TRANSIENT_PILL, _TRANSIENT_PILL_TIMER_ID
    cur = _TRANSIENT_PILL
    if cur is None or (gen is not None and cur[3] != gen):
        return False
    _TRANSIENT_PILL = None
    _TRANSIENT_PILL_TIMER_ID = None
    return True


def show_transient_pill(
    text: str,
    *,
    color: str = 'blue',
    duration: float = 1.0,
    boss: Any = None,
) -> None:
    """Display a temporary rounded pill on the right side of the tab bar for ``duration`` seconds."""
    global _TRANSIENT_PILL, _TRANSIENT_PILL_TIMER_ID, _TRANSIENT_PILL_GEN
    label = str(text or '').strip()
    if not label:
        return
    ttl = max(0.1, float(duration))
    _TRANSIENT_PILL_GEN += 1
    gen = _TRANSIENT_PILL_GEN
    _TRANSIENT_PILL = (label, color, time.monotonic() + ttl, gen)

    old_tid = _TRANSIENT_PILL_TIMER_ID
    _TRANSIENT_PILL_TIMER_ID = None
    if old_tid is not None:
        with suppress(Exception):
            from kitty.fast_data_types import remove_timer
            remove_timer(old_tid)

    b = boss if boss is not None else get_boss()
    mux_plugins.mark_tab_bars_dirty(b)

    def _on_expire(_tid: int = 0) -> None:
        mod = sys.modules.get('kitty_mux.tab_bar')
        clear_fn = getattr(mod, '_clear_transient_pill', None) if mod is not None else _clear_transient_pill
        if callable(clear_fn) and clear_fn(gen):
            cur_boss = b if b is not None else get_boss()
            mux_plugins.mark_tab_bars_dirty(cur_boss)

    with suppress(Exception):
        from kitty.fast_data_types import add_timer
        _TRANSIENT_PILL_TIMER_ID = add_timer(_on_expire, ttl, False)


def sync_theme(mode: str | None = None, *, force: bool = False) -> bool:
    """Refresh tab-bar Catppuccin globals when the active theme changes."""
    global _ACTIVE_THEME, HOST_ACCENT_PALETTE
    if mode is not None:
        target = mux_theme.normalize_mode(mode)
        changed = force or (target != _ACTIVE_THEME)
        if not changed:
            return False
    else:
        target, changed = mux_theme.read_theme_mode_cached(_THEME_CACHE)
        if not changed and not force:
            return False
    pal = mux_theme.get_palette(target)
    g = globals()
    for name in list(PALETTE.keys()):
        if name in pal:
            col = as_rgb(pal[name])
            g[f'C_{name.upper()}'] = col
            PALETTE[name] = col
    HOST_ACCENT_PALETTE = (
        PALETTE['blue'],
        PALETTE['pink'],
        PALETTE['green'],
        PALETTE['maroon'],
        PALETTE['teal'],
        PALETTE['peach'],
        PALETTE['mauve'],
        PALETTE['lavender'],
    )
    _ACTIVE_THEME = target
    return True


sync_theme(force=True)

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
    return telemetry.get_cached_session_cwds(host)


def get_cached_session_cmds(host: str) -> dict[str, tuple[str, str]]:
    """Compatibility shim: telemetry.py is the single source of truth (P1-3)."""
    metrics = telemetry.get_host_telemetry(host)
    if isinstance(metrics, dict) and isinstance(metrics.get('session_cmds'), dict):
        return dict(metrics['session_cmds'])
    return {}

ICON_ZOOM = '\U000f004c'     # 󰁌
ICON_OVERLAY = '\U000f0328'  # 󰌨
ICON_BELL = '\U000f009a'     # 󰂚
ICON_PREFIX = '\U000f030c'   # 󰌌
ICON_CPU = '\uf4bc'          # 
ICON_RAM = '\U000f061a'      # 󰘚
ICON_DISK = '\U000f02ca'     # 󰋊
ICON_LATENCY = '\U000f04c5'  # 󰓅

AGENT_ICONS = tab_model.AGENT_ICONS

_AUTO_SESSION_RE = re.compile(r'^s\d+$')


def _sb_cfg() -> dict[str, Any]:
    return tab_model.statusbar_config()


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
    return tab_model.display_host(host)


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
    return tab_model.compile_path_workspace_patterns()


def _workspace_or_dir(path: str | None) -> str:
    """Compatibility alias delegating to `tab_model.workspace_or_dir`."""
    return tab_model.workspace_or_dir(path)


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
    overlay_tab_ids, panel_overlay_tab_ids = registry.collect_overlay_tab_ids(boss)
    is_overlay_panel_os_win = registry.is_overlay_panel_window(active_win)
    active_is_in_pane_overlay = registry.is_in_pane_overlay_window(active_tab, active_win)
    active_tid = getattr(active_tab, 'id', None)
    active_tab_has_panel_overlay = (
        active_tid is not None and int(active_tid) in panel_overlay_tab_ids
    )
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
        'overlay_tab_ids': overlay_tab_ids,
        'panel_overlay_tab_ids': panel_overlay_tab_ids,
        'is_overlay_panel_os_win': is_overlay_panel_os_win,
        'active_is_in_pane_overlay': active_is_in_pane_overlay,
        'active_tab_has_panel_overlay': active_tab_has_panel_overlay,
    }
    _DRAW_SNAPSHOTS[os_window_id] = snap
    return snap


_SHELL_TITLE_RE = tab_model.SHELL_TITLE_RE
_USER_HOST_TITLE_RE = tab_model.USER_HOST_TITLE_RE
_CMD_PATH_TITLE_RE = tab_model.CMD_PATH_TITLE_RE
_PIN_TITLE_COUNT_RE = tab_model.PIN_TITLE_COUNT_RE
_VCS_UNRESOLVED_RE = tab_model.VCS_UNRESOLVED_RE
_VCS_SUBMIT_RE = tab_model.VCS_SUBMIT_RE


def _is_meaningful_app_title(title: str, local_cwd: str | None = None) -> bool:
    """Compatibility alias delegating to `tab_model.is_meaningful_app_title`."""
    return tab_model.is_meaningful_app_title(title, local_cwd)


def _in_shpool_attach_grace(window: Any) -> bool:
    return bool(telemetry.is_window_in_shpool_attach_grace(window))


def _extract_pane_pin_badge(window: Any, tab_obj: Any = None, tab_title: str = '') -> str:
    """Return pane `pin_badge`, with unified title-badge fallback gated on `pin_icon` (P0-3 / P2-1)."""
    return tab_model.extract_pane_pin_badge(
        getattr(window, 'user_vars', None) or {},
        window_title=(getattr(window, 'title', '') or '').strip(),
        tab_name=(getattr(tab_obj, 'name', '') or '').strip() if tab_obj is not None else '',
        tab_title=(tab_title or '').strip(),
        extra_titles=((getattr(tab_obj, 'title', '') or '').strip(),) if tab_obj is not None else (),
    )


def _is_managed_window(window: Any) -> bool:
    uv = getattr(window, 'user_vars', None) or {}
    if uv.get('shpool_session'):
        return True
    ident = registry.resolve_pane_identity(window, register=False)
    return bool(ident and ident.get('session'))


def _primary_tab_window(tab_obj: Any) -> Any:
    """Return the anchored primary pane for a tab's label/host/cwd via `tab_model.select_primary_window`."""
    if tab_obj is None:
        return None
    return tab_model.select_primary_window(
        getattr(tab_obj, 'windows', ()) or (),
        getattr(tab_obj, 'active_window', None),
        is_aux_fn=registry.is_aux_window,
        is_managed_fn=_is_managed_window,
    )


def _local_window_cwd(window: Any) -> str:
    if window is None:
        return ''
    with suppress(Exception):
        return (getattr(window, 'cwd_of_child', None) or '').strip()
    return ''


def _tab_summary(tab: TabBarData, snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    tab_obj = _get_tab_obj(tab.tab_id)
    windows = list(getattr(tab_obj, 'windows', ()) or ()) if tab_obj is not None else []
    active_win = getattr(tab_obj, 'active_window', None) if tab_obj is not None else None
    explicit_name = (getattr(tab_obj, 'name', '') or '').strip() if tab_obj is not None else ''
    tab_obj_title = (getattr(tab_obj, 'title', '') or '').strip() if tab_obj is not None else ''

    def _resolve_cwd(_w: Any, ctx: dict[str, Any]) -> str:
        h = (ctx.get('host') or '').strip()
        s = (ctx.get('session') or '').strip()
        if h and s:
            live = _resolve_remote_session_cwd(h, s)
            if live:
                return live
        return (ctx.get('cwd') or '').strip()

    eff_layout_name = tab.layout_name
    with suppress(Exception):
        ctl_mod = sys.modules.get('kitty_mux.ctl_server')
        get_st = getattr(ctl_mod, 'get_in_tab_overlay_tab_state', None) if ctl_mod is not None else None
        in_tab_st = get_st(tab.tab_id) if callable(get_st) else None
        if in_tab_st and in_tab_st.get('switched_to_stack') and str(eff_layout_name or '').split(':', 1)[0] == 'stack':
            eff_layout_name = in_tab_st.get('prev_layout_name') or 'splits'

    summary = tab_model.summarize_tab(
        windows,
        active_window=active_win,
        explicit_name=explicit_name,
        raw_tab_title=(tab.title or '').strip(),
        tab_obj_title=tab_obj_title,
        layout_name=eff_layout_name,
        num_windows=tab.num_windows,
        tab_needs_attention=bool(tab.needs_attention),
        is_aux_fn=registry.is_aux_window,
        is_managed_fn=_is_managed_window,
        agent_status_fn=lambda w: _effective_agent_status(w, snapshot),
        has_notification_fn=lambda w: telemetry.get_notification(w.id) is not None,
        in_attach_grace_fn=_in_shpool_attach_grace,
        context_fn=telemetry.detect_remote_context,
        resolve_cwd_fn=_resolve_cwd,
        local_cwd_fn=_local_window_cwd,
        is_local_host_fn=telemetry.is_local_host,
    )
    primary_win = summary['primary_window']
    host = summary['host']
    summary['os_icon'] = _remote_host_icon(primary_win, host) if host else ''
    ov_tabs = (snapshot or {}).get('overlay_tab_ids') or ()
    summary['has_overlay'] = bool(tab.tab_id in ov_tabs)
    return summary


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
    """Read remote session CWD from telemetry.py (fresh first, then sticky metadata; no SSH threads)."""
    return telemetry.get_cached_session_cwd(host, session)


def _remote_host_icon(win: Any, host: str) -> str:
    if host == 'local':
        return ICON_LOCAL
    os_id = telemetry.get_cached_os_id(host)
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


def _build_left_workspace_pill(
    os_window_id: int,
    win: Any,
    ctx: dict[str, str | None],
    kb_mode: str = '',
) -> tuple[list[tuple[str, int, bool]], int]:
    chip = ws_tab_helper.get_workspace_chip_info(os_window_id, active_win=win, active_ctx=ctx)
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
                count_suffix = f' {dots}'
            else:
                count_suffix = f' ·{scount}'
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
            count_suffix = f' {dots}'
        else:
            count_suffix = f' ·{scount}'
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
    tunnel_latency: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        'os_window_id': os_window_id,
        'active_window': active_win,
        'remote_host': remote_host,
        'is_local': (not remote_host or telemetry.is_local_host(remote_host)),
        'telemetry': metrics,
        'tunnel_latency': tunnel_latency,
        'palette': PALETTE,
        'config': mux_config.load_config(),
        'helpers': {
            'as_rgb': as_rgb,
            'ssh_bin': telemetry.SSH_BIN,
            'is_control_master_alive': telemetry.is_control_master_alive,
            'is_host_connected': ssh_util.is_host_connected,
            'run_remote_cmd': ssh_util.run_remote_cmd,
        },
    }


def _format_latency_label(tunnel_latency: dict[str, Any]) -> str | None:
    missed = int(tunnel_latency.get('missed_pings') or 0)
    if missed > 0:
        timeout_ms = int(tunnel_latency.get('ping_timeout_ms') or 5000)
        secs = max(1, int(round(timeout_ms / 1000.0)))
        return f'>{secs}s'
    p50 = tunnel_latency.get('p50_ms')
    p90 = tunnel_latency.get('p90_ms')
    last_rtt = tunnel_latency.get('last_rtt_ms')
    if (
        isinstance(p50, int)
        and isinstance(p90, int)
        and p90 >= int(p50 * 1.8)
        and (p90 - p50) >= 60
    ):
        return f'{p50}/{p90}ms'
    val = p90 if isinstance(p90, int) else (p50 if isinstance(p50, int) else last_rtt)
    if isinstance(val, int):
        return f'{val}ms'
    return None


def _build_latency_segment(
    tunnel_latency: dict[str, Any] | None,
    *,
    latency_mode: str | None = None,
) -> tuple[tuple[str, int, bool], int] | None:
    """Return `((text, fg, bold), evict_rank)` for an SSH tunnel latency chip, or None when hidden."""
    mode = (latency_mode or mux_config.ssh_latency_mode()).strip().lower()
    if mode == 'off' or not isinstance(tunnel_latency, dict):
        return None
    health = str(tunnel_latency.get('health') or 'unknown').strip().lower()
    if health == 'degraded':
        label = _format_latency_label(tunnel_latency) or 'lag'
        return ((f'{ICON_LATENCY} {label}', C_RED, True), 85)
    if health == 'elevated':
        label = _format_latency_label(tunnel_latency) or 'lag'
        return ((f'{ICON_LATENCY} {label}', C_YELLOW, True), 70)
    if mode == 'always' and health == 'ok':
        p50 = tunnel_latency.get('p50_ms')
        val = p50 if isinstance(p50, int) else tunnel_latency.get('last_rtt_ms')
        if isinstance(val, int):
            return ((f'{ICON_LATENCY} {val}ms', C_TEXT, False), 10)
    return None


def _build_sysstat_pill(
    metrics: dict[str, Any] | None,
    tunnel_latency: dict[str, Any] | None = None,
    *,
    latency_mode: str | None = None,
) -> tuple[list[tuple[str, int, bool]], int]:
    """Render CPU/RAM/Disk pill (with optional appended SSH latency indicator); dim stale metrics (F-5)."""
    lat_built = _build_latency_segment(tunnel_latency, latency_mode=latency_mode)
    lat_seg = lat_built[0] if lat_built is not None else None

    if not metrics:
        segs: list[tuple[str, int, bool]] = [(f'{ICON_CPU} …', C_SUBTEXT0, False)]
        if lat_seg is not None:
            segs.append((' ', C_SUBTEXT0, False))
            segs.append(lat_seg)
        return (segs, C_SURFACE1)

    is_fresh = bool(metrics.get('ok'))
    cpu_pct = metrics.get('cpu_pct')
    ram_pct = metrics.get('ram_pct')
    disk_pct = metrics.get('disk_pct')
    c_fg, c_bold = _metric_style(cpu_pct) if is_fresh else (C_SUBTEXT0, False)
    r_fg, r_bold = _metric_style(ram_pct) if is_fresh else (C_SUBTEXT0, False)
    d_fg, d_bold = _metric_style(disk_pct) if is_fresh else (C_SUBTEXT0, False)

    segs = []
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
        segs.append((f'{ICON_CPU} …', C_SUBTEXT0, False))
    if lat_seg is not None:
        segs.append((' ', C_SUBTEXT0 if not is_fresh else C_TEXT, False))
        segs.append(lat_seg)
    return (segs, C_SURFACE1)


def _plugin_evict_rank(order: int) -> int:
    """Eviction rank for external right-tray pills (lower drops first; always < notify=100 & kb_mode=200)."""
    if order < 20:
        return 20  # e.g. quota (order=15) drops right after sysstat (10)
    if order < 35:
        return 30  # e.g. dev_services (order=30)
    return 40      # e.g. auth status (order=40)


def _build_right_pills_with_meta(
    os_window_id: int,
    snapshot: dict[str, Any] | None = None,
) -> list[tuple[int, int, int, list[tuple[str, int, bool]], int]]:
    """Build right-aligned pills with `(order, seq, evict_rank, segments, bg)` (P0-2 / P0-3 / P1-1 / P1-3)."""
    ordered_pills: list[tuple[int, int, int, list[tuple[str, int, bool]], int]] = []
    seq = 0
    snap = snapshot or _DRAW_SNAPSHOTS.get(os_window_id) or _build_os_window_snapshot(os_window_id)

    # 0. Transient status pill, active overlay & keyboard mode indicators (high evict_rank)
    tp = _TRANSIENT_PILL
    if tp is not None:
        if time.monotonic() < tp[2]:
            tp_bg = PALETTE.get(tp[1], C_BLUE)
            ordered_pills.append((2, seq, 250, [(tp[0], C_CRUST, True)], tp_bg))
            seq += 1
        else:
            _clear_transient_pill(tp[3])

    kb_mode = snap['kb_mode']
    active_is_in_pane_overlay = bool(snap.get('active_is_in_pane_overlay'))
    active_tab_has_panel_overlay = bool(snap.get('active_tab_has_panel_overlay'))
    if active_is_in_pane_overlay:
        ov_text = f'{ICON_OVERLAY} overlay' if kb_mode else f'{ICON_OVERLAY} overlay · ⌘M pop'
        ordered_pills.append((4, seq, 190, [(ov_text, C_CRUST, True)], C_MAUVE))
        seq += 1
    elif active_tab_has_panel_overlay:
        ordered_pills.append((4, seq, 190, [(f'{ICON_OVERLAY} overlay', C_CRUST, True)], C_MAUVE))
        seq += 1

    if kb_mode:
        if kb_mode == 'prefix':
            mode_text = f'{ICON_PREFIX}'
        elif kb_mode == 'move_pane':
            mode_text = f'{ICON_PREFIX} pop (hjkl/n/f)' if active_is_in_pane_overlay else f'{ICON_PREFIX} move'
        elif kb_mode == '__visual_select__':
            vs_label = mux_state.get_visual_select_label(os_window_id)
            mode_text = f'{ICON_PREFIX} {vs_label or "pick pane"}'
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
            tab_muted = tab_model.is_tab_muted(t_wins)
            for w in t_wins:
                if tab_muted:
                    muted_win_ids.add(w.id)
                uv_w = getattr(w, 'user_vars', None) or {}
                if (
                    (uv_w.get('notify_suppress') or '').strip() == '1'
                    or (
                        (uv_w.get('notify_priority') or '').strip().lower() == 'none'
                        and (uv_w.get('notify_always') or '').strip() != '1'
                    )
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
                or (
                    (uv_w.get('notify_priority') or '').strip().lower() == 'none'
                    and (uv_w.get('notify_always') or '').strip() != '1'
                )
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
        u_cnt, s_cnt = tab_model.parse_vcs_badge_counts(uv_w.get('tab_badge') or '')
        vcs_unresolved += u_cnt
        vcs_submit += s_cnt

        st = _effective_agent_status(w, snap)
        in_grace = _in_shpool_attach_grace(w)
        pinfo = tab_model.classify_pane_alert(
            user_vars=uv_w,
            agent_status=st,
            needs_attention=bool(getattr(w, 'needs_attention', False)),
            has_notification=False,
            in_attach_grace=in_grace,
            window_title=(getattr(w, 'title', '') or '').strip(),
            tab_name=(getattr(t_obj, 'name', '') or '').strip() if t_obj is not None else '',
            tab_title=(getattr(t_obj, 'title', '') or '').strip() if t_obj is not None else '',
        )
        # P0-3: Count notify_priority='high' and pin_badge in ('0m', 'now') (with pinned title fallback).
        if pinfo['notify_priority'] == 'high' or pinfo['has_pin_alert']:
            high_alert_win_ids.add(w.id)

        if in_grace:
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
        if pinfo['has_bell']:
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

    # 2. System Telemetry pill (order=20, evict_rank=10 when healthy; boosted on SSH latency alerts)
    metrics: dict[str, Any] | None = None
    tunnel_latency: dict[str, Any] | None = None
    if mux_config.feature_enabled('telemetry', True):
        telemetry.ensure_poller_started()
        metrics = telemetry.get_host_telemetry(remote_host)
        tunnel_latency = telemetry.get_host_tunnel_latency(remote_host)
        lat_mode = mux_config.ssh_latency_mode()
        lat_built = _build_latency_segment(tunnel_latency, latency_mode=lat_mode)
        sys_evict = max(10, lat_built[1]) if lat_built is not None else 10
        sys_segs, sys_bg = _build_sysstat_pill(metrics, tunnel_latency, latency_mode=lat_mode)
        ordered_pills.append((20, seq, sys_evict, sys_segs, sys_bg))
        seq += 1

    # 3. External plugin right-tray pills (~/.config/kitty/kitty_mux.d/*.py)
    pctx = _plugin_context(os_window_id, win, remote_host, metrics, tunnel_latency=tunnel_latency)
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
    left_segs, left_bg = _build_left_workspace_pill(
        os_window_id,
        snap['primary_win'],
        snap['active_ctx'],
        kb_mode=snap['kb_mode'],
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


def _truncate_tab_label(label: str, max_cols: int) -> str:
    """Truncate a tab label to at most `max_cols` display columns with `…`."""
    if max_cols <= 0:
        return ''
    if tui_term.display_width(label) <= max_cols:
        return label
    if max_cols == 1:
        return '…'
    out: list[str] = []
    width = 0
    limit = max_cols - 1
    for ch in label:
        cw = tui_term.char_width(ch)
        if width + cw > limit:
            break
        out.append(ch)
        width += cw
    stem = ''.join(out).rstrip()
    return f'{stem}…' if stem else '…'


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
    max_title_length: int = 0,
) -> None:
    label = info['label']
    pin_icon = info.get('pin_icon') or ''
    pin_badge = info.get('pin_badge') or ''
    tab_badge = info.get('tab_badge') or ''
    notify_priority = info.get('notify_priority') or ''
    notify_suppress = bool(info.get('notify_suppress'))
    notify_always = bool(info.get('notify_always'))
    eff_none = (notify_priority == 'none') and not notify_always
    is_always_tint = notify_always or notify_priority in ('low', 'high')

    extra_bits: list[str] = []
    if tab_badge:
        extra_bits.append(tab_badge)
    if info['is_zoomed']:
        extra_bits.append(ICON_ZOOM)
    if info.get('has_overlay'):
        extra_bits.append(ICON_OVERLAY)

    has_pin_alert = (
        bool(info.get('has_pin_alert'))
        if 'has_pin_alert' in info
        else (bool(pin_icon) and pin_badge in ('0m', 'now') and not eff_none)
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
        and not eff_none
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
            elif is_always_tint:
                pin_bg = C_PEACH
            else:
                pin_bg = chip_accent
            _draw_solid_pill(screen, bar_bg, [(pin_text, C_CRUST, True)], pin_bg)
        elif is_alert:
            _draw_solid_pill(screen, bar_bg, [(pin_text, C_CRUST, True)], C_YELLOW)
        else:
            pin_fg = C_OVERLAY0 if notify_suppress else (C_YELLOW if is_always_tint else C_SUBTEXT0)
            _draw_solid_pill(screen, bar_bg, [(pin_text, pin_fg, False)], C_SURFACE1)
        return

    budget = max(5, max_tab_length - len(str(index)) - len(suffix) - 5)
    if max_title_length > 0:
        budget = min(budget, max_title_length)
    label = _truncate_tab_label(label, budget)

    if tab.is_active:
        act_fg = C_OVERLAY0 if notify_suppress else (C_YELLOW if is_always_tint else C_TEXT)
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
        norm_fg = C_OVERLAY0 if notify_suppress else (C_YELLOW if is_always_tint else C_SUBTEXT0)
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


def _overlay_panel_title(window: Any, max_len: int = 36) -> str:
    if window is None:
        return 'overlay'
    ident = registry.resolve_pane_identity(window, register=False) or {}
    raw = (ident.get('pane_title') or '').strip()
    if not raw:
        raw = (getattr(window, 'title', '') or '').strip()
    if not raw or raw.lower() in ('bash', 'zsh', 'sh', 'fish', 'ssh'):
        raw = 'overlay'
    raw = raw.replace('\n', ' ').replace('\r', ' ').strip()
    if len(raw) > max_len:
        raw = raw[: max(1, max_len - 1)] + '…'
    return raw


def _draw_overlay_panel_footer(
    screen: Screen,
    bar_bg: int,
    os_window_id: int,
    snap: dict[str, Any],
    *,
    is_last: bool,
    for_layout: bool,
) -> int:
    """Render a minimal 1-line Catppuccin Mocha modal footer for floating `os-panel` overlays."""
    kb_mode = snap['kb_mode']
    active_win = snap.get('active_win')
    max_title = max(1, screen.columns - 6)
    title_budget = min(max_title, max(12, min(36, screen.columns // 3)))
    title = _overlay_panel_title(active_win, max_len=title_budget)
    left_bg = C_YELLOW if kb_mode else C_MAUVE
    _draw_solid_pill(screen, bar_bg, [(f'{ICON_OVERLAY} {title}', C_CRUST, True)], left_bg)
    left_end = screen.cursor.x

    if is_last and not for_layout:
        avail = screen.columns - (left_end + 1)
        if kb_mode == 'move_pane':
            full_segs = [(f'{ICON_PREFIX} pop: hjkl split · n new tab · f dock', C_CRUST, True)]
            short_segs = [(f'{ICON_PREFIX} pop (hjkl/n/f)', C_CRUST, True)]
            right_bg = C_YELLOW
        elif kb_mode == 'prefix':
            full_segs = [(f'{ICON_PREFIX} ! tab · w close', C_CRUST, True)]
            short_segs = [(f'{ICON_PREFIX} ! tab', C_CRUST, True)]
            right_bg = C_YELLOW
        elif kb_mode:
            full_segs = [(f'{ICON_PREFIX} {kb_mode}', C_CRUST, True)]
            short_segs = full_segs
            right_bg = C_YELLOW
        else:
            full_segs = [
                ('⌘M', C_TEXT, True),
                (' hjkl split · ', C_SUBTEXT0, False),
                ('n', C_TEXT, True),
                (' new tab · ', C_SUBTEXT0, False),
                ('f', C_TEXT, True),
                (' dock', C_SUBTEXT0, False),
            ]
            short_segs = [('⌘M', C_TEXT, True), (' pop', C_SUBTEXT0, False)]
            right_bg = C_SURFACE0

        chosen = full_segs if _pill_width(full_segs) <= avail else (short_segs if _pill_width(short_segs) <= avail else None)
        if chosen is not None:
            pill_w = _pill_width(chosen)
            start_x = max(left_end + 1, screen.columns - pill_w)
            gap = start_x - screen.cursor.x
            if gap > 0:
                _draw_seg(screen, ' ' * gap, C_TEXT, bar_bg)
            _draw_solid_pill(screen, bar_bg, chosen, right_bg)
        _DRAW_SNAPSHOTS.pop(os_window_id, None)
    return left_end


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
    if index == 1:
        sync_theme()
    bar_bg = _bar_bg(draw_data)
    os_wid = draw_data.os_window_id
    snap = _build_os_window_snapshot(os_wid) if index == 1 else (_DRAW_SNAPSHOTS.get(os_wid) or _build_os_window_snapshot(os_wid))

    if snap.get('is_overlay_panel_os_win'):
        return _draw_overlay_panel_footer(
            screen,
            bar_bg,
            os_wid,
            snap,
            is_last=is_last,
            for_layout=bool(extra_data.for_layout),
        )

    if index == 1:
        _draw_left_chips(screen, bar_bg, os_wid, snap)

    info = _tab_summary(tab, snapshot=snap)
    max_title_length = max(0, int(getattr(draw_data, 'max_tab_title_length', 0) or 0))
    _draw_single_tab_pill(
        screen,
        bar_bg,
        tab,
        index,
        max_tab_length,
        info,
        kb_mode=snap['kb_mode'],
        chip_accent=snap['chip_accent'],
        max_title_length=max_title_length,
    )
    _draw_seg(screen, ' ', C_TEXT, bar_bg)
    tab_end = screen.cursor.x

    if is_last and not extra_data.for_layout:
        _draw_right_tray(screen, bar_bg, tab_end, os_wid, snapshot=snap)
        _DRAW_SNAPSHOTS.pop(os_wid, None)

    return tab_end
