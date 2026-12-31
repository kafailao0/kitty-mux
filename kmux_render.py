"""Catppuccin Mocha TUI rendering for kmux (sessions tree, hosts picker, workspaces list, and Spotlight tab finder)."""

from __future__ import annotations

import re
from typing import Any

from . import kmux_tree
from . import state as shpool_state
from . import tui_term

RST = tui_term.RST
BOLD = tui_term.BOLD
NOBOLD = tui_term.NOBOLD
DIM = tui_term.DIM

FG_CRUST = tui_term.FG_CRUST
FG_SURFACE0 = tui_term.FG_SURFACE0
FG_SURFACE1 = tui_term.FG_SURFACE1
FG_OVERLAY0 = tui_term.FG_OVERLAY0
FG_SUBTEXT0 = tui_term.FG_SUBTEXT0
FG_TEXT = tui_term.FG_TEXT
FG_BLUE = tui_term.FG_BLUE
FG_LAVENDER = tui_term.FG_LAVENDER
FG_MAUVE = tui_term.FG_MAUVE
FG_GREEN = tui_term.FG_GREEN
FG_TEAL = tui_term.FG_TEAL
FG_PEACH = tui_term.FG_PEACH
FG_PINK = tui_term.FG_PINK
FG_MAROON = tui_term.FG_MAROON
FG_YELLOW = tui_term.FG_YELLOW
FG_RED = tui_term.FG_RED

BG_SURFACE0 = tui_term.BG_SURFACE0
BG_SURFACE1 = tui_term.BG_SURFACE1
BG_MAUVE = tui_term.BG_MAUVE

_COLOR_FG: dict[str, str] = {
    'blue': FG_BLUE,
    'mauve': FG_MAUVE,
    'green': FG_GREEN,
    'peach': FG_PEACH,
    'pink': FG_PINK,
    'lavender': FG_LAVENDER,
    'maroon': FG_MAROON,
    'teal': FG_TEAL,
}
_COLOR_BG: dict[str, str] = {
    'blue': tui_term.BG_BLUE,
    'mauve': tui_term.BG_MAUVE,
    'green': tui_term.BG_GREEN,
    'peach': tui_term.BG_PEACH,
    'pink': tui_term.bg(0xF5, 0xC2, 0xE7),
    'lavender': tui_term.BG_LAVENDER,
    'maroon': tui_term.bg(0xEB, 0xA0, 0xAC),
    'teal': tui_term.BG_TEAL,
}

_ANSI_RE = re.compile(r'\033\[[0-9;?]*[A-Za-z]')


def vis_len(s: str) -> int:
    return sum(tui_term.char_width(ch) for ch in _ANSI_RE.sub('', s))


def truncate_plain(s: str, max_w: int) -> str:
    if max_w <= 0:
        return ''
    if vis_len(s) <= max_w:
        return s
    if max_w == 1:
        return '…'
    out: list[str] = []
    w = 0
    limit = max_w - 1
    for ch in s:
        cw = tui_term.char_width(ch)
        if w + cw > limit:
            break
        out.append(ch)
        w += cw
    return ''.join(out) + '…'


def wrap_plain(text: str, width: int) -> list[str]:
    if width <= 4:
        return [truncate_plain(text, max(1, width))]
    lines: list[str] = []
    for raw_line in text.splitlines() or ['']:
        words = raw_line.split()
        if not words:
            lines.append('')
            continue
        cur = ''
        for word in words:
            if not cur:
                cur = word if vis_len(word) <= width else truncate_plain(word, width)
            elif vis_len(cur) + 1 + vis_len(word) <= width:
                cur = f'{cur} {word}'
            else:
                lines.append(cur)
                cur = word if vis_len(word) <= width else truncate_plain(word, width)
        if cur:
            lines.append(cur)
    return lines


def pad_box_line(content: str, inner_w: int, bg: str = '') -> str:
    pad = max(0, inner_w - vis_len(content))
    if bg:
        return f'{bg}{content}{bg}{" " * pad}{RST}'
    return f'{content}{" " * pad}{RST}'


def fit_footer_lines(
    hints: list[tuple[str, str]],
    max_w: int,
    *,
    max_lines: int = 2,
) -> list[str]:
    sep = f' {FG_SURFACE1}·{RST} '
    sep_w = 3
    limit = max(1, int(max_lines))
    rows: list[str] = []
    parts: list[str] = []
    used = 0
    for key, desc in hints:
        piece = f'{FG_LAVENDER}{BOLD}{key}{RST} {FG_OVERLAY0}{desc}{RST}'
        piece_w = vis_len(key) + 1 + vis_len(desc)
        needed = piece_w if not parts else sep_w + piece_w
        if used + needed > max_w:
            if not parts:
                rows.append(f'{FG_OVERLAY0}{truncate_plain(f"{key} {desc}", max_w)}{RST}')
                if len(rows) >= limit:
                    return rows
                continue
            rows.append(sep.join(parts))
            if len(rows) >= limit:
                return rows
            parts = []
            used = 0
            if piece_w > max_w:
                rows.append(f'{FG_OVERLAY0}{truncate_plain(f"{key} {desc}", max_w)}{RST}')
                if len(rows) >= limit:
                    return rows
                continue
            parts.append(piece)
            used = piece_w
        else:
            parts.append(piece)
            used += needed
    if parts:
        rows.append(sep.join(parts))
    return rows or ['']


def fit_footer(hints: list[tuple[str, str]], max_w: int) -> str:
    return fit_footer_lines(hints, max_w, max_lines=1)[0]


_AGENT_GLYPH_STYLE: dict[str, tuple[str, str]] = {
    'running': ('\u2726', FG_LAVENDER),             # ✦
    'idle': ('\u2727', FG_OVERLAY0),                # ✧
    'done': ('\u2714', f'{FG_GREEN}{BOLD}'),        # ✔
    'needs_input': ('?', f'{FG_YELLOW}{BOLD}'),     # ?
    'error': ('\u2716', f'{FG_RED}{BOLD}'),         # ✖
}
_ICON_TO_STATUS: dict[str, str] = {glyph: st for st, (glyph, _) in _AGENT_GLYPH_STYLE.items()}
_THEME_CACHE: list[Any] = []


def sync_theme(mode: str | None = None, *, force: bool = False) -> bool:
    """Refresh ANSI palette globals and derived lookup maps when the theme changes."""
    from . import theme as mux_theme
    if mode is not None:
        target = mux_theme.normalize_mode(mode)
        prev = str(_THEME_CACHE[3]) if len(_THEME_CACHE) == 4 else ''
        if not force and target == prev:
            return False
        _THEME_CACHE[:] = ['', -1, -1, target]
    else:
        target, changed = mux_theme.read_theme_mode_cached(_THEME_CACHE)
        if not changed and not force:
            return False
    tui_term.sync_theme(target)
    mux_theme.sync_ansi_globals(globals(), target)
    pal = mux_theme.get_palette(target)
    for k in ('blue', 'mauve', 'green', 'peach', 'pink', 'lavender', 'maroon', 'teal'):
        _COLOR_FG[k] = mux_theme.ansi_fg(pal[k])
        _COLOR_BG[k] = mux_theme.ansi_bg(pal[k])
    _AGENT_GLYPH_STYLE.update({
        'running': ('\u2726', FG_LAVENDER),
        'idle': ('\u2727', FG_OVERLAY0),
        'done': ('\u2714', f'{FG_GREEN}{BOLD}'),
        'needs_input': ('?', f'{FG_YELLOW}{BOLD}'),
        'error': ('\u2716', f'{FG_RED}{BOLD}'),
    })
    return True


def _parse_agent_statuses(item: dict[str, Any]) -> list[str]:
    raw_list = item.get('agent_statuses')
    if isinstance(raw_list, (list, tuple)) and raw_list:
        out = [str(s).strip().lower() for s in raw_list if str(s).strip().lower() in _AGENT_GLYPH_STYLE]
        if out:
            return out[:3]
    raw_single = item.get('agent_status')
    if isinstance(raw_single, (list, tuple)):
        out = [str(s).strip().lower() for s in raw_single if str(s).strip().lower() in _AGENT_GLYPH_STYLE]
        if out:
            return out[:3]
    elif isinstance(raw_single, str) and raw_single.strip():
        out = [
            tok.strip().lower()
            for tok in raw_single.replace(',', ' ').split()
            if tok.strip().lower() in _AGENT_GLYPH_STYLE
        ]
        if out:
            return out[:3]
    raw_icons = (item.get('agent_icons') or '').strip()
    if raw_icons:
        out = [_ICON_TO_STATUS[ch] for ch in raw_icons if ch in _ICON_TO_STATUS]
        if out:
            return out[:3]
    return []


def _format_tab_indicators(item: dict[str, Any], bg: str, *, title_text: str = '') -> tuple[str, int]:
    """Return `(styled_suffix, vis_width)` for a tab's live badge/agent/alert/mute/zoom indicators."""
    notify_suppress = bool(item.get('notify_suppress'))
    notify_always = bool(item.get('notify_always'))
    notify_priority = (item.get('notify_priority') or '').strip().lower()
    suppressed = notify_suppress or (notify_priority == 'none' and not notify_always)
    has_alert = bool(item.get('has_alert')) and not suppressed
    has_bell = bool(item.get('has_bell')) and not suppressed
    pin_badge = (item.get('pin_badge') or '').strip()
    tab_badge = (item.get('tab_badge') or '').strip()
    is_zoomed = bool(item.get('is_zoomed'))
    statuses = _parse_agent_statuses(item)

    pieces: list[tuple[str, str]] = []  # (plain_text, styled_text)

    if pin_badge:
        dup_in_title = bool(
            title_text
            and title_text.endswith(pin_badge)
            and (f'·{pin_badge}' in title_text or f'({pin_badge})' in title_text)
        )
        if not dup_in_title:
            p_style = FG_OVERLAY0 if notify_suppress else f'{FG_YELLOW}{BOLD}'
            pieces.append((pin_badge, f'{RST}{bg}{p_style}{pin_badge}{RST}{bg}'))

    if statuses:
        a_plain = ''.join(_AGENT_GLYPH_STYLE[s][0] for s in statuses)
        if notify_suppress:
            a_styled = f'{RST}{bg}{FG_OVERLAY0}{a_plain}{RST}{bg}'
        else:
            a_styled = ''.join(
                f'{RST}{bg}{_AGENT_GLYPH_STYLE[s][1]}{_AGENT_GLYPH_STYLE[s][0]}{RST}{bg}'
                for s in statuses
            )
        pieces.append((a_plain, a_styled))

    has_alert_agent_icon = any(s in ('done', 'needs_input', 'error') for s in statuses)
    if has_bell or (has_alert and not has_alert_agent_icon):
        pieces.append((kmux_tree.ICON_BELL, f'{RST}{bg}{FG_YELLOW}{BOLD}{kmux_tree.ICON_BELL}{RST}{bg}'))

    if tab_badge:
        tb_style = FG_OVERLAY0 if notify_suppress else FG_PEACH
        pieces.append((tab_badge, f'{RST}{bg}{tb_style}{tab_badge}{RST}{bg}'))

    if notify_suppress:
        pieces.append((kmux_tree.ICON_MUTED, f'{RST}{bg}{FG_OVERLAY0}{kmux_tree.ICON_MUTED}{RST}{bg}'))

    if is_zoomed:
        pieces.append((kmux_tree.ICON_ZOOM, f'{RST}{bg}{FG_OVERLAY0}{kmux_tree.ICON_ZOOM}{RST}{bg}'))

    if not pieces:
        return ('', 0)
    plain = ' ' + ' '.join(p for p, _ in pieces)
    styled = f'{bg} ' + f'{bg} '.join(s for _, s in pieces)
    return (styled, vis_len(plain))


def _format_session_indicators(
    item: dict[str, Any],
    bg: str,
    *,
    max_w: int | None = None,
) -> tuple[str, int]:
    """Return `(styled_suffix, vis_width)` for a session row's live alert/agent/VCS/pin/mute rollup."""
    counts = item.get('agent_counts') or {}
    running = int(counts.get('running') or 0)
    done = int(counts.get('done') or 0)
    needs_input = int(counts.get('needs_input') or 0)
    error = int(counts.get('error') or 0)
    vcs = item.get('vcs_counts') or {}
    vcs_unresolved = int(vcs.get('unresolved') or 0)
    vcs_submit = int(vcs.get('submit') or 0)
    other_tab_badges = [str(b).strip() for b in (item.get('other_tab_badges') or ()) if str(b).strip()]
    pin_badges_raw = item.get('pin_badges') or ()
    pin_badges: list[tuple[str, str]] = []
    for entry in pin_badges_raw:
        if isinstance(entry, (list, tuple)) and len(entry) >= 2:
            ic = str(entry[0] or '').strip()
            bd = str(entry[1] or '').strip()
            if ic and bd:
                pin_badges.append((ic, bd))
    has_urgent_pin = any(bd in ('0m', 'now') for _, bd in pin_badges)
    has_alert = bool(item.get('has_alert'))
    has_bell = bool(item.get('has_bell'))
    all_muted = bool(item.get('all_muted'))

    pieces: list[tuple[str, str]] = []
    if running > 0:
        txt = f'\u2726{running}' if running > 1 else '\u2726'
        pieces.append((txt, f'{RST}{bg}{FG_LAVENDER}{txt}{RST}{bg}'))
    if done > 0:
        txt = f'\u2714{done}' if done > 1 else '\u2714'
        pieces.append((txt, f'{RST}{bg}{FG_GREEN}{BOLD}{txt}{RST}{bg}'))
    if needs_input > 0:
        txt = f'?{needs_input}' if needs_input > 1 else '?'
        pieces.append((txt, f'{RST}{bg}{FG_YELLOW}{BOLD}{txt}{RST}{bg}'))
    if error > 0:
        txt = f'\u2716{error}' if error > 1 else '\u2716'
        pieces.append((txt, f'{RST}{bg}{FG_RED}{BOLD}{txt}{RST}{bg}'))
    if vcs_unresolved > 0:
        txt = f'\uf0e5{vcs_unresolved}'
        pieces.append((txt, f'{RST}{bg}{FG_PEACH}{txt}{RST}{bg}'))
    if vcs_submit > 0:
        txt = f'\uf427{vcs_submit}'
        pieces.append((txt, f'{RST}{bg}{FG_GREEN}{BOLD}{txt}{RST}{bg}'))
    for ob in other_tab_badges:
        pieces.append((ob, f'{RST}{bg}{FG_PEACH}{ob}{RST}{bg}'))
    has_agent_alert = (done > 0 or needs_input > 0 or error > 0)
    if (has_bell and not has_agent_alert) or (has_alert and not has_agent_alert and not has_urgent_pin):
        pieces.append((kmux_tree.ICON_BELL, f'{RST}{bg}{FG_YELLOW}{BOLD}{kmux_tree.ICON_BELL}{RST}{bg}'))
    for ic, bd in pin_badges:
        txt = f'{ic}{bd}'
        if bd in ('0m', 'now'):
            styled = f'{RST}{bg}{FG_YELLOW}{BOLD}{txt}{RST}{bg}'
        else:
            styled = f'{RST}{bg}{FG_LAVENDER}{ic}{FG_YELLOW}{bd}{RST}{bg}'
        pieces.append((txt, styled))
    if all_muted:
        pieces.append((kmux_tree.ICON_MUTED, f'{RST}{bg}{FG_OVERLAY0}{kmux_tree.ICON_MUTED}{RST}{bg}'))

    if not pieces:
        return ('', 0)
    if max_w is not None:
        if max_w < 3:
            return ('', 0)
        fitted: list[tuple[str, str]] = []
        used_w = 2  # leading '  '
        for p_plain, p_styled in pieces:
            pw = vis_len(p_plain)
            sep_w = 1 if fitted else 0
            if used_w + sep_w + pw > max_w:
                break
            fitted.append((p_plain, p_styled))
            used_w += sep_w + pw
        pieces = fitted
        if not pieces:
            return ('', 0)
    plain = '  ' + ' '.join(p for p, _ in pieces)
    styled = f'{bg}  ' + f'{bg} '.join(s for _, s in pieces)
    return (styled, vis_len(plain))


def render_tabs_tui(st: kmux_tree.TuiState, cols: int, lines: int) -> str:
    sync_theme()
    st.ui_buttons = {}
    st.ui_row_buttons = {}
    st.ui_row_map = {}
    st.ui_row_cols = (0, 0)
    st.ui_chevron_cols = (0, 0)
    cols = max(28, cols)
    lines = max(8, lines)
    box_w = min(74, max(28, cols - 2))
    inner_w = box_w - 2
    left_pad = ' ' * max(0, (cols - box_w) // 2)

    filtered = st.filtered_tabs()
    total = len(st.tabs_items)
    n_filt = len(filtered)
    if n_filt == 0:
        st.tabs_idx = 0
        st.tabs_scroll = 0
    else:
        st.tabs_idx = max(0, min(st.tabs_idx, n_filt - 1))

    max_body = max(3, min(24, lines - 6))
    body_h = max(3, min(max_body, max(n_filt, 3)))
    if st.tabs_idx < st.tabs_scroll:
        st.tabs_scroll = st.tabs_idx
    elif st.tabs_idx >= st.tabs_scroll + body_h:
        st.tabs_scroll = st.tabs_idx - body_h + 1
    st.tabs_scroll = max(0, min(st.tabs_scroll, max(0, n_filt - body_h)))

    is_join_pane = (getattr(st, 'tabs_action', 'jump') == 'join_pane')
    base_cnt = f'{n_filt}/{total}' if st.tabs_query.strip() else f'{total} tab{"s" if total != 1 else ""}'
    src_lbl = (getattr(st, 'join_src_label', '') or '').strip() if is_join_pane else ''
    if is_join_pane and src_lbl and inner_w >= 42:
        lbl_t = truncate_plain(src_lbl, max(6, inner_w - vis_len(base_cnt) - 14))
        count_str = f' move {lbl_t} · {base_cnt} '
    else:
        count_str = f' {base_cnt} '
    dashes_left = max(1, inner_w - vis_len(count_str) - 1)
    top_border = f'{left_pad}{FG_SURFACE1}╭{"─" * dashes_left}{FG_OVERLAY0}{count_str}{FG_SURFACE1}─╮{RST}'
    div_border = f'{left_pad}{FG_SURFACE1}├{"─" * inner_w}┤{RST}'
    bot_border = f'{left_pad}{FG_SURFACE1}╰{"─" * inner_w}╯{RST}'

    if is_join_pane:
        prompt_prefix = f' {FG_PEACH}{BOLD}⇢{RST}  {FG_SUBTEXT0}move pane → tab:{RST} '
    else:
        prompt_prefix = f' {FG_MAUVE}{BOLD}\uf002{RST}  {FG_SUBTEXT0}goto tab:{RST} '
    q_avail = max(4, inner_w - vis_len(prompt_prefix) - 2)
    q_disp = st.tabs_query[-q_avail:] if len(st.tabs_query) > q_avail else st.tabs_query
    search_row = pad_box_line(f'{prompt_prefix}{FG_TEXT}{BOLD}{q_disp}{FG_MAUVE}▏{RST}', inner_w)

    body_rows: list[str] = []
    visible_tabs: list[dict[str, Any]] = []
    if not filtered:
        body_rows.append(pad_box_line(f' {FG_OVERLAY0}No matching tabs{RST}', inner_w))
    else:
        visible_tabs = filtered[st.tabs_scroll : st.tabs_scroll + body_h]
        for off, tab in enumerate(visible_tabs):
            selected = (st.tabs_scroll + off) == st.tabs_idx
            bg = BG_SURFACE0 if selected else ''
            ptr = f'{bg}{FG_MAUVE}{BOLD}▸{RST}' if selected else f'{bg} '

            pin = (tab.get('pin_icon') or '').strip()
            badge = (tab.get('pin_badge') or '').strip()
            label = (tab.get('label') or '').strip()
            title = (tab.get('title') or '').strip()
            host = tab.get('host') or 'local'
            host_disp = tab.get('host_disp') or 'local'
            ws_name = tab.get('ws_name') or 'local'
            color = tab.get('color') or 'teal'
            win_num = int(tab.get('win_num') or 1)
            in_cur = bool(tab.get('in_current_win', True))
            is_active = bool(tab.get('is_active'))

            sess_fg = _COLOR_FG.get(color, FG_TEAL)
            is_unmanaged_local = (
                host == 'local'
                and (tab.get('session_name') == '__local__' or not ws_name or ws_name == 'local')
            )
            sess_text = 'local' if is_unmanaged_local else (f'{host_disp}:{ws_name}' if ws_name else host_disp)
            win_tag = '' if in_cur else f' [W{win_num}]'
            active_dot = '●' if is_active else ''
            right_plain = f'{sess_text}{active_dot}{win_tag}'
            right_styled = f'{bg}{sess_fg}{sess_text}{RST}'
            if active_dot:
                right_styled += f'{bg}{FG_GREEN}{active_dot}{RST}'
            if win_tag:
                right_styled += f'{bg}{FG_OVERLAY0}{win_tag}{RST}'
            right_w = vis_len(right_plain)

            left_budget = max(8, inner_w - right_w - 5)
            tab_pos = tab.get('tab_pos') if is_join_pane else None
            pos_plain = f'{int(tab_pos)} ' if (isinstance(tab_pos, int) and tab_pos > 0) else ''
            pos_styled = f'{bg}{FG_OVERLAY0}{pos_plain}{RST}' if pos_plain else ''
            prefix_icon = f'{pin} ' if pin else ''
            notify_suppress = bool(tab.get('notify_suppress'))
            notify_always = bool(tab.get('notify_always'))
            notify_priority = (tab.get('notify_priority') or '').strip().lower()
            eff_none = (notify_priority == 'none') and not notify_always
            has_alert = bool(tab.get('has_alert')) and not notify_suppress and not eff_none
            ind_styled, ind_w = _format_tab_indicators(tab, bg, title_text=label)
            if vis_len(pos_plain) + vis_len(prefix_icon) + ind_w + 4 > left_budget:
                ind_styled, ind_w = '', 0
            show_title = bool(
                title
                and title.lower() != label.lower()
                and not pin
                and title not in ('bash', 'zsh', 'fish', 'sh', 'ssh')
            )

            if notify_suppress:
                name_fg = f'{bg}{FG_OVERLAY0}{BOLD}' if selected else f'{bg}{FG_OVERLAY0}'
                pin_fg = FG_OVERLAY0
            elif has_alert:
                name_fg = f'{bg}{FG_YELLOW}{BOLD}'
                pin_fg = f'{FG_YELLOW}{BOLD}'
            elif notify_always or notify_priority == 'low':
                name_fg = f'{bg}{FG_YELLOW}{BOLD}' if selected else f'{bg}{FG_YELLOW}'
                pin_fg = FG_YELLOW
            else:
                name_fg = f'{bg}{FG_TEXT}{BOLD}' if selected else f'{bg}{FG_TEXT}'
                pin_fg = FG_LAVENDER
            icon_styled = f'{pos_styled}{bg}{pin_fg}{prefix_icon}{RST}' if prefix_icon else pos_styled
            used_w = vis_len(pos_plain) + vis_len(prefix_icon) + ind_w
            rem_w = max(4, left_budget - used_w)

            if show_title and rem_w > vis_len(label) + 5:
                lbl_t = truncate_plain(label, rem_w)
                t_avail = rem_w - vis_len(lbl_t) - 3
                title_t = truncate_plain(title, t_avail) if t_avail >= 3 else ''
                if title_t:
                    left_styled = f'{icon_styled}{name_fg}{lbl_t}{RST}{bg}{FG_OVERLAY0} · {title_t}{RST}{ind_styled}'
                else:
                    left_styled = f'{icon_styled}{name_fg}{lbl_t}{RST}{ind_styled}'
            else:
                lbl_t = truncate_plain(label, rem_w)
                left_styled = f'{icon_styled}{name_fg}{lbl_t}{RST}{ind_styled}'

            left_part = f' {ptr} {left_styled}'
            gap = max(1, inner_w - vis_len(left_part) - right_w - 1)
            row = f'{left_part}{bg}{" " * gap}{right_styled}{bg} {RST}'
            body_rows.append(pad_box_line(row, inner_w, bg=bg))

    while len(body_rows) < body_h:
        body_rows.append(pad_box_line('', inner_w))

    if st.busy_msg:
        footer_line = f'{left_pad}{FG_YELLOW}{truncate_plain(st.busy_msg, box_w)}{RST}'
    elif st.toast:
        c = FG_GREEN if st.toast_kind == 'ok' else (FG_RED if st.toast_kind == 'err' else FG_SUBTEXT0)
        footer_line = f'{left_pad}{c}{truncate_plain(st.toast, box_w)}{RST}'
    else:
        if is_join_pane:
            hints = [
                ('Enter', 'join'),
                ('↑/↓/Tab', 'select'),
                ('^U', 'clear'),
                ('Esc', 'cancel'),
            ]
        else:
            hints = [
                ('Enter', 'jump'),
                ('↑/↓/Tab', 'select'),
                ('^U', 'clear'),
                ('^S', 'sessions'),
                ('Esc', 'close'),
            ]
        footer_line = f'{left_pad} {fit_footer(hints, box_w - 1)}'

    total_h = 1 + 1 + 1 + len(body_rows) + 1 + 1
    top_blank = max(0, (lines - total_h) // 2)
    if visible_tabs:
        first_tab_row = 1 + top_blank + 3
        for off in range(len(visible_tabs)):
            st.ui_row_map[first_tab_row + off] = st.tabs_scroll + off
        pad_w = len(left_pad)
        st.ui_row_cols = (pad_w + 2, pad_w + box_w - 1)
    out: list[str] = ['\033[H\033[2J']
    out.extend(['\r\n'] * top_blank)
    out.append(top_border + '\r\n')
    out.append(f'{left_pad}{FG_SURFACE1}│{RST}{search_row}{FG_SURFACE1}│{RST}\r\n')
    out.append(div_border + '\r\n')
    for row in body_rows:
        out.append(f'{left_pad}{FG_SURFACE1}│{RST}{row}{FG_SURFACE1}│{RST}\r\n')
    out.append(bot_border + '\r\n')
    out.append(footer_line)
    return ''.join(out)


def _build_expand_all_button(all_expanded: bool, max_w: int) -> str:
    if max_w < 7:
        return ''
    if all_expanded:
        bg = BG_SURFACE1
        glyph = f'{FG_MAUVE}▴'
        cands = (
            f'{bg} {FG_LAVENDER}{BOLD}Tab{RST}{bg} {glyph} {FG_TEXT}Collapse all {RST}',
            f'{bg} {FG_LAVENDER}{BOLD}Tab{RST}{bg} {glyph} {FG_TEXT}All {RST}',
            f'{bg} {glyph} {FG_TEXT}All {RST}',
        )
    else:
        bg = BG_SURFACE0
        glyph = f'{FG_TEAL}▾'
        cands = (
            f'{bg} {FG_LAVENDER}{BOLD}Tab{RST}{bg} {glyph} {FG_TEXT}Expand all {RST}',
            f'{bg} {FG_LAVENDER}{BOLD}Tab{RST}{bg} {glyph} {FG_TEXT}All {RST}',
            f'{bg} {glyph} {FG_TEXT}All {RST}',
        )
    for cand in cands:
        if vis_len(cand) <= max_w:
            return cand
    return ''


def _build_search_tabs_button(max_w: int) -> str:
    if max_w < 3:
        return ''
    bg = BG_SURFACE0
    cands = (
        f'{bg} {FG_LAVENDER}{BOLD}f{RST}{bg} {FG_BLUE}\uf002 {FG_TEXT}Search {RST}',
        f'{bg} {FG_LAVENDER}{BOLD}f{RST}{bg} {FG_BLUE}\uf002 {RST}',
        f'{bg} {FG_BLUE}\uf002 {RST}',
    )
    for cand in cands:
        if vis_len(cand) <= max_w:
            return cand
    return ''


def _render_header(
    st: kmux_tree.TuiState,
    box_w: int,
    left_pad: str,
) -> tuple[str, dict[str, tuple[int, int]]]:
    pill = f'{BG_MAUVE}{FG_CRUST}{BOLD} kmux {RST}'
    pill_w = vis_len(pill)
    target_badge = f' → {st.attach_target_label}' if st.attach_target_label else ''
    exp_styled = ''
    search_styled = ''
    if st.view == 'tree':
        raw_tree_t = 'Sessions · by window' if st.group_by == 'window' else 'Sessions · by host'
        exp_keys = st.expandable_session_keys()
        has_expandable = bool(exp_keys)
        all_expanded = has_expandable and exp_keys.issubset(st.expanded_sessions)

        pref_right_max = box_w - pill_w - 1 - vis_len(raw_tree_t) - 1
        hard_right_max = box_w - pill_w - 1 - min(vis_len(raw_tree_t), 8) - 1
        eff_right_max = pref_right_max

        if has_expandable:
            exp_styled = _build_expand_all_button(all_expanded, pref_right_max)
            if not exp_styled:
                exp_styled = _build_expand_all_button(all_expanded, hard_right_max)
                eff_right_max = hard_right_max

        exp_w = vis_len(exp_styled)
        rem_for_search = eff_right_max - (exp_w + 1 if exp_w else 0)
        search_styled = _build_search_tabs_button(rem_for_search)
        if not search_styled and eff_right_max < hard_right_max:
            search_styled = _build_search_tabs_button(hard_right_max - (exp_w + 1 if exp_w else 0))
            if search_styled:
                eff_right_max = hard_right_max

        parts: list[str] = []
        if search_styled:
            parts.append(search_styled)
        if exp_styled:
            parts.append(exp_styled)
        btns_joined = ' '.join(parts)
        btns_w = vis_len(btns_joined)

        if st.remote_syncing:
            sync_full = f'{FG_YELLOW}{kmux_tree.ICON_SYNC} syncing…{RST}'
            sync_short = f'{FG_YELLOW}{kmux_tree.ICON_SYNC}{RST}'
            if btns_joined and vis_len(sync_full) + 2 + btns_w <= eff_right_max:
                right_styled = f'{sync_full}  {btns_joined}'
            elif btns_joined and vis_len(sync_short) + 1 + btns_w <= eff_right_max:
                right_styled = f'{sync_short} {btns_joined}'
            elif btns_joined:
                right_styled = btns_joined
            else:
                right_styled = sync_full
        else:
            right_styled = btns_joined

        max_title = max(4, box_w - pill_w - vis_len(right_styled) - (2 if right_styled else 1))
        title = f'{FG_TEXT}{BOLD}{truncate_plain(raw_tree_t, max_title)}{RST}'
    elif st.view == 'hosts':
        right_label = f'{len(st.hosts)} host{"s" if len(st.hosts) != 1 else ""}'
        right_styled = f'{FG_OVERLAY0}{right_label}{RST}'
        max_title = max(4, box_w - pill_w - vis_len(right_styled) - 2)
        title = f'{FG_TEXT}{BOLD}{truncate_plain(f"Select Host{target_badge}", max_title)}{RST}'
    else:
        if st.ws_loading:
            right_styled = f'{FG_YELLOW}loading…{RST}'
        elif st.ws_error is not None:
            right_styled = f'{FG_RED}error{RST}'
        else:
            cnt = len(st.workspaces)
            right_styled = f'{FG_OVERLAY0}{cnt} workspace{"s" if cnt != 1 else ""}{RST}'
        max_title = max(4, box_w - pill_w - vis_len(right_styled) - 2)
        title = f'{FG_MAUVE}{BOLD}{truncate_plain(f"{st.host}{target_badge}", max_title)}{RST}'

    hdr_left = f'{pill} {title}'
    gap = max(1, box_w - vis_len(hdr_left) - vis_len(right_styled)) if right_styled else max(0, box_w - vis_len(hdr_left))
    btn_cols: dict[str, tuple[int, int]] = {}
    right_end = len(left_pad) + vis_len(hdr_left) + gap + vis_len(right_styled)
    cursor_end = right_end
    if exp_styled:
        ew = vis_len(exp_styled)
        btn_cols['expand_all'] = (cursor_end - ew + 1, cursor_end)
        cursor_end = cursor_end - ew - 1
    if search_styled:
        sw = vis_len(search_styled)
        btn_cols['search_tabs'] = (cursor_end - sw + 1, cursor_end)
    return (f'{left_pad}{hdr_left}{" " * gap}{right_styled}', btn_cols)


def _build_attach_all_button(count: int, selected: bool, max_w: int) -> str:
    if count <= 0 or max_w < 5:
        return ''
    pbg = BG_SURFACE1 if selected else BG_SURFACE0
    cands = (
        f'{pbg} {FG_LAVENDER}{BOLD}A{RST}{pbg} {FG_TEAL}\u2913 {FG_TEXT}Attach all ({count}) {RST}',
        f'{pbg} {FG_LAVENDER}{BOLD}A{RST}{pbg} {FG_TEAL}\u2913 {FG_TEXT}Attach all {RST}',
        f'{pbg} {FG_TEAL}\u2913 {FG_TEXT}All ({count}) {RST}',
        f'{pbg} {FG_TEAL}\u2913 {FG_TEXT}All {RST}',
    )
    for cand in cands:
        if vis_len(cand) <= max_w:
            return cand
    return ''


def _render_tree_row(item: dict[str, Any], selected: bool, inner_w: int) -> str:
    row, _btns = _render_tree_row_with_buttons(item, selected, inner_w)
    return row


def _render_tree_row_with_buttons(
    item: dict[str, Any],
    selected: bool,
    inner_w: int,
) -> tuple[str, list[tuple[str, int, int, dict[str, Any]]]]:
    bg = BG_SURFACE0 if selected else ''
    pointer = f'{bg}{FG_MAUVE}{BOLD}▸{RST}{bg}' if selected else ' '
    kind = item.get('kind')
    avail = inner_w - 4

    if kind == 'window_header':
        wn = item.get('win_num', 1)
        cur_tag = ' (current)' if item.get('is_current') else ''
        left_t = f'▾ {kmux_tree.ICON_WIN} Window {wn}{cur_tag}'
        lfg = f'{FG_BLUE}{BOLD}' if selected else f'{FG_SUBTEXT0}{BOLD}'
        row = f' {pointer} {bg}{lfg}{truncate_plain(left_t, avail)}{RST}'
        return (pad_box_line(row, inner_w, bg=bg), [])

    if kind == 'host_header':
        h_name = item.get('host', '')
        h_disp = kmux_tree.display_host(h_name)
        os_ic = item.get('os_icon') or kmux_tree.os_icon_for_host(h_name)
        waking_msg = str(item.get('waking') or '')
        connecting = bool(item.get('connecting'))
        disconnected = bool(item.get('disconnected'))
        sess_cnt = int(item.get('session_count') or 0)
        att_ids = [str(w) for w in (item.get('attachable_ws_ids') or ()) if w]
        att_cnt = len(att_ids)
        if waking_msg:
            glyph = '⚡'
            left_t = f'{glyph} {os_ic} {h_disp}' if os_ic else f'{glyph} {h_disp}'
            right_t = waking_msg
            lfg = f'{FG_YELLOW}{BOLD}' if selected else FG_YELLOW
            rfg = f'{FG_YELLOW}{BOLD}' if selected else FG_YELLOW
        elif connecting:
            glyph = '◌'
            left_t = f'{glyph} {os_ic} {h_disp}' if os_ic else f'{glyph} {h_disp}'
            right_t = 'connecting…'
            lfg = f'{FG_YELLOW}{BOLD}' if selected else FG_YELLOW
            rfg = f'{FG_YELLOW}{BOLD}' if selected else FG_YELLOW
        elif disconnected:
            glyph = '○'
            left_t = f'{glyph} {os_ic} {h_disp}' if os_ic else f'{glyph} {h_disp}'
            right_t = 'disconnected'
            lfg = f'{FG_SUBTEXT0}{BOLD}' if selected else FG_OVERLAY0
            rfg = FG_YELLOW if selected else f'{FG_OVERLAY0}{DIM}'
        elif sess_cnt == 0:
            glyph = '○'
            left_t = f'{glyph} {os_ic} {h_disp}' if os_ic else f'{glyph} {h_disp}'
            right_t = 'no workspaces'
            lfg = f'{FG_BLUE}{BOLD}' if selected else FG_SUBTEXT0
            rfg = FG_SUBTEXT0 if selected else FG_OVERLAY0
        else:
            glyph = '▾'
            left_t = f'{glyph} {os_ic} {h_disp}' if os_ic else f'{glyph} {h_disp}'
            right_t = ''
            lfg = f'{FG_BLUE}{BOLD}' if selected else f'{FG_SUBTEXT0}{BOLD}'
            rfg = FG_OVERLAY0

        if not waking_msg and not connecting and not disconnected and att_cnt > 0:
            left_min = max(4, min(vis_len(left_t), 12))
            btn_budget = avail - left_min - 2
            btn_styled = _build_attach_all_button(att_cnt, selected, btn_budget)
            if btn_styled:
                btn_w = vis_len(btn_styled)
                left_t_fit = truncate_plain(left_t, max(1, avail - btn_w - 2))
                mid_gap = max(2, avail - vis_len(left_t_fit) - btn_w)
                row = f' {pointer} {bg}{lfg}{left_t_fit}{RST}{bg}{" " * mid_gap}{btn_styled}'
                x_start = 3 + vis_len(left_t_fit) + mid_gap
                x_end = x_start + btn_w - 1
                btns: list[tuple[str, int, int, dict[str, Any]]] = [
                    ('attach_all_host', x_start, x_end, {'host': h_name, 'ws_ids': att_ids}),
                ]
                return (pad_box_line(row, inner_w, bg=bg), btns)

        if right_t and avail >= vis_len(left_t) + vis_len(right_t) + 2:
            mid_gap = max(2, avail - vis_len(left_t) - vis_len(right_t))
            row = f' {pointer} {bg}{lfg}{left_t}{RST}{bg}{" " * mid_gap}{rfg}{right_t}{RST}'
        else:
            row = f' {pointer} {bg}{lfg}{truncate_plain(left_t, avail)}{RST}'
        return (pad_box_line(row, inner_w, bg=bg), [])

    return (_render_tree_row_body(item, selected, inner_w, bg, pointer, kind, avail), [])


def _render_tree_row_body(
    item: dict[str, Any],
    selected: bool,
    inner_w: int,
    bg: str,
    pointer: str,
    kind: Any,
    avail: int,
) -> str:

    if kind == 'tab':
        t_num = int(item.get('tab_idx') or 0) + 1
        t_title = (item.get('title') or '').strip()
        t_pc = int(item.get('panes_count') or 1)
        t_act = bool(item.get('is_active'))
        pin_icon = (item.get('pin_icon') or '').strip()
        notify_suppress = bool(item.get('notify_suppress'))
        notify_always = bool(item.get('notify_always'))
        notify_priority = (item.get('notify_priority') or '').strip().lower()
        eff_none = (notify_priority == 'none') and not notify_always
        has_alert = bool(item.get('has_alert')) and not notify_suppress and not eff_none

        indent = '      '
        inner_avail = max(10, avail - len(indent))

        right_parts_plain: list[str] = []
        right_parts_styled: list[str] = []
        if t_pc > 1:
            p_txt = f'{kmux_tree.ICON_PANES} {t_pc}'
            right_parts_plain.append(p_txt)
            right_parts_styled.append(f'{RST}{bg}{FG_OVERLAY0}{p_txt}')
        if t_act:
            right_parts_plain.append('●')
            right_parts_styled.append(f'{RST}{bg}{FG_GREEN}●')
        right_plain = ' '.join(right_parts_plain)
        right_styled = f'{bg} '.join(right_parts_styled)
        right_w = vis_len(right_plain)

        left_budget = max(6, inner_avail - (right_w + 1 if right_w else 0))
        num_str = f'{t_num} '
        pin_prefix = f'{pin_icon} ' if pin_icon else ''
        prefix_w = len(num_str) + vis_len(pin_prefix)
        ind_styled, ind_w = _format_tab_indicators(item, bg, title_text=t_title)
        if prefix_w + 4 + ind_w > left_budget:
            ind_styled, ind_w = '', 0

        title_max = max(1, left_budget - prefix_w - ind_w)
        title_t = truncate_plain(t_title, title_max)
        used_left = prefix_w + vis_len(title_t) + ind_w
        mid_gap = max(1 if right_w else 0, inner_avail - used_left - right_w)

        if notify_suppress:
            num_fg = FG_OVERLAY0
            pin_fg = FG_OVERLAY0
            tfg = f'{FG_OVERLAY0}{BOLD}' if selected else FG_OVERLAY0
        elif has_alert:
            num_fg = f'{FG_YELLOW}{BOLD}'
            pin_fg = f'{FG_YELLOW}{BOLD}'
            tfg = f'{FG_YELLOW}{BOLD}'
        elif notify_always or notify_priority == 'low':
            num_fg = FG_YELLOW
            pin_fg = FG_YELLOW
            tfg = f'{FG_YELLOW}{BOLD}' if (selected or t_act) else FG_YELLOW
        else:
            num_fg = FG_OVERLAY0
            pin_fg = FG_LAVENDER
            tfg = f'{FG_TEXT}{BOLD}' if (selected or t_act) else FG_SUBTEXT0

        pin_styled = f'{RST}{bg}{pin_fg}{pin_prefix}' if pin_prefix else ''
        row = (
            f' {pointer} {bg}{indent}{num_fg}{num_str}{pin_styled}{RST}{bg}{tfg}{title_t}{ind_styled}'
            f'{RST}{bg}{" " * mid_gap}{right_styled}{RST}'
        )
        return pad_box_line(row, inner_w, bg=bg)

    # kind == 'session'
    is_shpool = bool(item.get('is_shpool'))
    attached_here = bool(item.get('attached_here'))
    is_active = bool(item.get('is_active'))
    detached = bool(item.get('detached'))
    owner_host = (item.get('owner_host') or '').strip()
    tc = int(item.get('tabs_count') or 0)
    pc = int(item.get('panes_count') or 0)
    meta_cnt = f'{kmux_tree.ICON_TABS} {tc} {kmux_tree.ICON_PANES} {pc}'
    exp_glyph = ('▾' if item.get('_expanded') else '▸') if item.get('_expandable') else ' '

    if is_shpool:
        ws_lbl = item.get('ws_name') or item.get('ws_id') or 'main'
        s_label = f"{kmux_tree.display_host(item.get('host', ''))}:{ws_lbl}" if item.get('_show_host') else ws_lbl
        scolor = _COLOR_FG.get(item.get('color') or 'blue', FG_BLUE)
        if not attached_here:
            dot = f'{scolor}●'
            if owner_host:
                badge = f'{kmux_tree.ICON_OWNER} {owner_host}'
                badge_fg = FG_YELLOW
            else:
                badge = f'{kmux_tree.ICON_DETACHED} detached'
                badge_fg = FG_OVERLAY0
            nfg = f'{scolor}{BOLD}' if selected else scolor
        elif detached:
            dot = f'{FG_YELLOW}●'
            badge = f'{kmux_tree.ICON_DETACHED} detached'
            badge_fg = FG_YELLOW
            nfg = f'{FG_YELLOW}{BOLD}' if selected else FG_YELLOW
        elif is_active:
            dot = f'{scolor}●'
            badge = ''
            badge_fg = FG_OVERLAY0
            nfg = f'{scolor}{BOLD}'
        else:
            dot = f'{scolor}●'
            badge = ''
            badge_fg = FG_OVERLAY0
            nfg = f'{scolor}{BOLD}' if selected else scolor
    else:
        s_label = 'unmanaged'
        dot = f'{FG_TEAL}●'
        badge = ''
        badge_fg = FG_OVERLAY0
        nfg = f'{FG_TEAL}{BOLD}' if (selected or is_active) else FG_TEAL

    indent = '  '
    prefix_w = len(indent) + 4
    inner_avail = max(10, avail - prefix_w)
    badge_str = f' {badge}' if badge else ''
    right_total_w = vis_len(meta_cnt) + vis_len(badge_str)
    ind_budget = max(0, inner_avail - right_total_w - min(max(4, vis_len(s_label)), 10) - 2)
    ind_styled, ind_w = _format_session_indicators(item, bg, max_w=ind_budget)
    if ind_w > 0 and (inner_avail - right_total_w - 2) < (4 + ind_w):
        ind_styled, ind_w = '', 0
    label_max = max(4, inner_avail - right_total_w - ind_w - 2)
    label_t = truncate_plain(s_label, label_max)
    mid_gap = max(1, inner_avail - vis_len(label_t) - ind_w - right_total_w)
    row = (
        f' {pointer} {bg}{indent}{FG_OVERLAY0}{exp_glyph} {bg}{dot} {bg}{nfg}{label_t}{ind_styled}'
        f'{RST}{bg}{" " * mid_gap}{FG_OVERLAY0}{meta_cnt}{bg}{badge_fg}{badge_str}{RST}'
    )
    return pad_box_line(row, inner_w, bg=bg)


def _render_tree_rows(
    st: kmux_tree.TuiState,
    inner_w: int,
    body_h: int,
) -> tuple[list[str], str, int, dict[int, list[tuple[str, int, int, dict[str, Any]]]]]:
    card_rows: list[str] = []
    row_btns: dict[int, list[tuple[str, int, int, dict[str, Any]]]] = {}
    if st.tree_error:
        head = truncate_plain(f'Failed to query Kitty windows: {st.tree_error}', inner_w - 2)
        card_rows.append(pad_box_line(f' {FG_RED}{BOLD}{head}{RST}', inner_w))
        return (card_rows, '', 0, row_btns)

    eff_body_h = body_h
    if st.snapshot_warning:
        warn_txt = truncate_plain(f'⚠ {st.snapshot_warning}', inner_w - 2)
        card_rows.append(pad_box_line(f' {FG_YELLOW}{BOLD}{warn_txt}{RST}', inner_w))
        eff_body_h = max(2, body_h - 1)

    t_items = st.filtered_tree()
    if not t_items:
        if st.tree_filter:
            msg = f'No matches for "{st.tree_filter}"'
        elif st.group_by == 'window':
            msg = 'No open windows (press v for by host)'
        else:
            msg = 'No hosts or sessions found'
        card_rows.append(pad_box_line(f' {FG_OVERLAY0}{truncate_plain(msg, inner_w - 2)}{RST}', inner_w))
        return (card_rows, '', 0, row_btns)

    st.tree_idx = max(0, min(st.tree_idx, max(0, len(t_items) - 1)))
    if st.tree_idx < st.tree_scroll:
        st.tree_scroll = st.tree_idx
    elif st.tree_idx >= st.tree_scroll + eff_body_h:
        st.tree_scroll = st.tree_idx - eff_body_h + 1
    st.tree_scroll = max(0, min(st.tree_scroll, max(0, len(t_items) - eff_body_h)))
    visible = t_items[st.tree_scroll : st.tree_scroll + eff_body_h]
    scroll_info = f'{st.tree_scroll + 1}-{st.tree_scroll + len(visible)}/{len(t_items)}' if len(t_items) > eff_body_h else ''

    for offset, item in enumerate(visible):
        row_s, btns = _render_tree_row_with_buttons(item, (st.tree_scroll + offset) == st.tree_idx, inner_w)
        card_rows.append(row_s)
        if btns:
            row_btns[offset] = btns
    return (card_rows, scroll_info, len(visible), row_btns)


def _render_hosts_rows(st: kmux_tree.TuiState, inner_w: int, body_h: int) -> tuple[list[str], str]:
    items = st.filtered_hosts()
    st.host_idx = max(0, min(st.host_idx, len(items) - 1))
    if st.host_idx < st.host_scroll:
        st.host_scroll = st.host_idx
    elif st.host_idx >= st.host_scroll + body_h:
        st.host_scroll = st.host_idx - body_h + 1
    st.host_scroll = max(0, min(st.host_scroll, max(0, len(items) - body_h)))
    visible = items[st.host_scroll : st.host_scroll + body_h]
    scroll_info = f'{st.host_scroll + 1}-{st.host_scroll + len(visible)}/{len(items)}' if len(items) > body_h else ''

    card_rows: list[str] = []
    for offset, item in enumerate(visible):
        selected = (st.host_scroll + offset) == st.host_idx
        bg = BG_SURFACE0 if selected else ''
        pointer = f'{FG_MAUVE}{BOLD}▸{RST}' if selected else ' '
        if item is None:
            label = truncate_plain('+ Custom host…', inner_w - 4)
            fg_c = f'{FG_TEAL}{BOLD}' if selected else FG_TEAL
            card_rows.append(pad_box_line(f' {pointer} {bg}{fg_c}{label}{RST}', inner_w, bg=bg))
        else:
            sub = item.subtitle
            avail = inner_w - 4
            afg = f'{FG_TEXT}{BOLD}' if selected else FG_TEXT
            if sub and avail >= 22:
                sub_t = truncate_plain(sub, max(8, avail // 2))
                alias_t = truncate_plain(item.alias, max(6, avail - vis_len(sub_t) - 2))
                mid_gap = max(2, avail - vis_len(alias_t) - vis_len(sub_t))
                row = f' {pointer} {bg}{afg}{alias_t}{bg}{" " * mid_gap}{FG_OVERLAY0}{sub_t}{RST}'
            else:
                row = f' {pointer} {bg}{afg}{truncate_plain(item.alias, avail)}{RST}'
            card_rows.append(pad_box_line(row, inner_w, bg=bg))
    return (card_rows, scroll_info)


def _render_workspaces_rows(st: kmux_tree.TuiState, inner_w: int, body_h: int) -> tuple[list[str], str]:
    card_rows: list[str] = []
    if st.ws_loading and not st.workspaces:
        msg = truncate_plain(f'Connecting to {st.host}…', inner_w - 2)
        card_rows.append(pad_box_line(f' {FG_YELLOW}○ {msg}{RST}', inner_w))
        return (card_rows, '')
    if st.ws_error is not None:
        head = truncate_plain(f'Failed to list workspaces on {st.host}:', inner_w - 2)
        card_rows.append(pad_box_line(f' {FG_RED}{BOLD}{head}{RST}', inner_w))
        for wline in wrap_plain(st.ws_error, max(10, inner_w - 4))[: max(1, body_h - 3)]:
            card_rows.append(pad_box_line(f'   {FG_SUBTEXT0}{wline}{RST}', inner_w))
        card_rows.append(pad_box_line('', inner_w))
        back_lbl = 'sessions' if st.return_to_tree else 'hosts'
        hint = truncate_plain(f'Press r to retry · R to reset SSH · Esc for {back_lbl}', inner_w - 2)
        card_rows.append(pad_box_line(f' {FG_OVERLAY0}{hint}{RST}', inner_w))
        return (card_rows, '')

    rows = st.filtered_workspaces()
    if not rows:
        msg = (
            f'No workspaces match "{st.ws_filter}" (Esc to clear)'
            if st.ws_filter
            else 'No workspaces yet. Press n (or Enter) to create one.'
        )
        card_rows.append(pad_box_line(f' {FG_OVERLAY0}{truncate_plain(msg, inner_w - 2)}{RST}', inner_w))
        return (card_rows, '')

    st.ws_idx = max(0, min(st.ws_idx, len(rows) - 1))
    if st.ws_idx < st.ws_scroll:
        st.ws_scroll = st.ws_idx
    elif st.ws_idx >= st.ws_scroll + body_h:
        st.ws_scroll = st.ws_idx - body_h + 1
    st.ws_scroll = max(0, min(st.ws_scroll, max(0, len(rows) - body_h)))
    visible = rows[st.ws_scroll : st.ws_scroll + body_h]
    scroll_info = f'{st.ws_scroll + 1}-{st.ws_scroll + len(visible)}/{len(rows)}' if len(rows) > body_h else ''

    for offset, ws in enumerate(visible):
        selected = (st.ws_scroll + offset) == st.ws_idx
        bg = BG_SURFACE0 if selected else ''
        pointer = f'{FG_MAUVE}{BOLD}▸{RST}' if selected else ' '
        wname = ws.get('name') or ws['id']
        tc = int(ws.get('tabs_count') or 0)
        pc = int(ws.get('panes_count') or 0)
        att = int(ws.get('attached_panes') or 0)
        owner = (ws.get('owner_host') or '').strip()
        if att > 0:
            dot = f'{FG_GREEN}●'
            st_fg = FG_GREEN
            status_disp = f'{tc}t·{pc}p · {owner}' if owner else f'{tc}t·{pc}p · attached'
        else:
            dot = f'{FG_YELLOW}○'
            st_fg = FG_YELLOW
            status_disp = f'{tc}t·{pc}p · detached'

        avail = inner_w - 4
        nfg = f'{FG_TEXT}{BOLD}' if selected else FG_TEXT
        if avail >= 26:
            st_t = truncate_plain(status_disp, min(28, max(10, avail // 2)))
            name_t = truncate_plain(wname, max(6, avail - vis_len(st_t) - 4))
            mid_gap = max(2, avail - vis_len(name_t) - vis_len(st_t) - 2)
            row = f' {pointer} {bg}{nfg}{name_t}{bg}{" " * mid_gap}{dot} {bg}{st_fg}{st_t}{RST}'
        else:
            row = f' {pointer} {bg}{dot} {bg}{nfg}{truncate_plain(wname, max(4, avail - 2))}{RST}'
        card_rows.append(pad_box_line(row, inner_w, bg=bg))
    return (card_rows, scroll_info)


def _render_status_and_hints(
    st: kmux_tree.TuiState,
    box_w: int,
    left_pad: str,
    *,
    max_footer_lines: int = 2,
) -> tuple[str, list[str]]:
    if st.mode == 'prompt_host':
        label = 'Host (alias or user@host): ' if box_w >= 42 else 'Host: '
        val = st.input_buf[-max(1, box_w - vis_len(label) - 1):]
        status_line = f'{left_pad}{FG_TEAL}{BOLD}{label}{RST}{FG_TEXT}{val}{FG_MAUVE}▏{RST}'
    elif st.mode == 'prompt_new':
        if st.attach_target == 'new':
            label = 'New workspace in new window (blank=main): ' if box_w >= 54 else 'New (new win): '
        else:
            label = 'New workspace name (blank=main): ' if box_w >= 46 else 'Workspace: '
        val = st.input_buf[-max(1, box_w - vis_len(label) - 1):]
        status_line = f'{left_pad}{FG_GREEN}{BOLD}{label}{RST}{FG_TEXT}{val}{FG_MAUVE}▏{RST}'
    elif st.mode == 'prompt_rename':
        label = 'Rename workspace: '
        val = st.input_buf[-max(1, box_w - vis_len(label) - 1):]
        status_line = f'{left_pad}{FG_BLUE}{BOLD}{label}{RST}{FG_TEXT}{val}{FG_MAUVE}▏{RST}'
    elif st.mode == 'confirm_kill':
        msg = truncate_plain(f"Kill workspace '{st.target_ws_name}' & all its shells? [y/N]", box_w)
        status_line = f'{left_pad}{FG_RED}{BOLD}{msg}{RST}'
    elif st.mode == 'move_win':
        targets = st.move_targets[:9]
        sel_idx = max(0, min(st.move_win_idx, len(targets)))
        parts: list[str] = []
        for idx, winfo in enumerate(targets):
            wn = winfo['win_num']
            lbl = truncate_plain(winfo['label'], 14)
            cur_tag = '*' if winfo.get('is_current') else ''
            if idx == sel_idx:
                parts.append(f'{BG_MAUVE}{FG_CRUST}{BOLD} [{wn}] {lbl}{cur_tag} {RST}')
            else:
                parts.append(f'{FG_LAVENDER}{BOLD}[{wn}]{RST} {FG_TEXT if cur_tag else FG_SUBTEXT0}{lbl}{cur_tag}{RST}')
        if sel_idx >= len(targets):
            parts.append(f'{BG_TEAL}{FG_CRUST}{BOLD} [n] new {RST}')
        else:
            parts.append(f'{FG_TEAL}{BOLD}[n]{RST} {FG_TEAL}new{RST}')
        if st.move_win_action == 'attach':
            ws_lbl = truncate_plain(st.target_ws_name or 'session', 14)
            prefix = f'Attach {ws_lbl} to: ' if box_w >= 54 else 'Attach to: '
        else:
            prefix = 'Move session to: ' if box_w >= 50 else 'Move to: '
        status_line = f'{left_pad}{FG_SUBTEXT0}{prefix}{RST}' + '  '.join(parts)
    elif st.mode == 'move_tab':
        parts = []
        for idx, tinfo in enumerate(st.move_tab_targets[:9]):
            lbl = truncate_plain(tinfo['label'], 16)
            if idx == st.move_tab_idx:
                parts.append(f'{BG_MAUVE}{FG_CRUST}{BOLD} [{idx + 1}] {lbl} {RST}')
            else:
                parts.append(f'{FG_LAVENDER}{BOLD}[{idx + 1}]{RST} {FG_SUBTEXT0}{lbl}{RST}')
        status_line = f'{left_pad}{FG_SUBTEXT0}Move tab to: {RST}' + '  '.join(parts)
    elif st.mode == 'pick_color':
        pool = shpool_state.SESSION_COLOR_POOL
        swatches: list[str] = []
        for idx, cname in enumerate(pool):
            fg_c = _COLOR_FG.get(cname, FG_TEXT)
            bg_c = _COLOR_BG.get(cname, BG_MAUVE)
            if idx == st.color_idx:
                swatches.append(f'{bg_c}{FG_CRUST}{BOLD} {cname} {RST}')
            else:
                swatches.append(f'{fg_c}●{RST}{FG_OVERLAY0}{cname}{RST}')
        status_line = f'{left_pad}{FG_SUBTEXT0}Color: {RST}' + ' '.join(swatches)
    elif st.busy_msg:
        status_line = f'{left_pad}{FG_YELLOW}{truncate_plain(st.busy_msg, box_w)}{RST}'
    elif st.toast:
        c = FG_GREEN if st.toast_kind == 'ok' else (FG_RED if st.toast_kind == 'err' else FG_SUBTEXT0)
        status_line = f'{left_pad}{c}{truncate_plain(st.toast, box_w)}{RST}'
    else:
        status_line = ''

    if st.mode == 'filter':
        hints = [('Enter', 'apply'), ('Esc', 'clear'), ('^U', 'erase')]
    elif st.mode in ('prompt_host', 'prompt_new', 'prompt_rename'):
        hints = [('Enter', 'confirm'), ('Esc', 'cancel'), ('^U', 'clear')]
    elif st.mode == 'confirm_kill':
        hints = [('y', 'kill'), ('n/Esc', 'cancel')]
    elif st.mode == 'move_win':
        act_lbl = 'attach' if st.move_win_action == 'attach' else 'move'
        hints = [('1-9', 'window'), ('←/→', 'select'), ('Enter', act_lbl), ('n', 'new win'), ('Esc', 'cancel')]
    elif st.mode == 'move_tab':
        hints = [('1-9', 'pick'), ('←/→', 'select'), ('Enter', 'move'), ('Esc', 'cancel')]
    elif st.mode == 'pick_color':
        hints = [('←/→', 'choose'), ('Enter', 'apply'), ('Esc', 'cancel')]
    elif st.view == 'tree':
        t_items = st.filtered_tree()
        cur_item = t_items[st.tree_idx] if (t_items and 0 <= st.tree_idx < len(t_items)) else None
        cur_kind = cur_item.get('kind') if cur_item else ''
        if st.group_by == 'window':
            if cur_item and cur_kind == 'tab':
                hints = [
                    ('Enter', 'jump'), ('m', 'move'), ('n', 'new'), ('Tab', 'all'), ('v', 'by host'),
                ]
            elif cur_item and cur_kind == 'session' and not cur_item.get('is_shpool'):
                hints = [
                    ('Enter', 'jump'), ('K/J', 'reorder'), ('Space', 'expand'), ('Tab', 'all'),
                    ('n', 'new'), ('v', 'by host'),
                ]
            else:
                hints = [
                    ('Enter', 'jump'), ('K/J', 'reorder'), ('Space', 'expand'), ('Tab', 'all'),
                    ('m', 'move'), ('d', 'detach'), ('e', 'rename'), ('x', 'kill'),
                    ('c', 'color'), ('v', 'by host'),
                ]
        elif cur_kind == 'host_header':
            can_wake = bool(cur_item and cur_item.get('can_wake'))
            if cur_item and cur_item.get('waking'):
                hints = [
                    ('n', 'new'), ('N', 'new win'), ('R', 'reset SSH'),
                    ('H', 'custom'), ('v', 'by win'),
                ]
            elif cur_item and cur_item.get('connecting'):
                hints = ([('w', 'wake')] if can_wake else []) + [
                    ('n', 'new'), ('N', 'new win'), ('R', 'reset SSH'),
                    ('H', 'custom'), ('v', 'by win'),
                ]
            elif cur_item and cur_item.get('disconnected'):
                hints = [('Enter', 'connect')] + ([('w', 'wake')] if can_wake else []) + [
                    ('n', 'new'), ('N', 'new win'),
                    ('R', 'reset SSH'), ('H', 'custom'), ('v', 'by win'),
                ]
            elif cur_item and int(cur_item.get('session_count') or 0) == 0:
                hints = [
                    ('Enter', 'new'), ('N', 'new win'), ('R', 'reset SSH'),
                    ('H', 'custom'), ('v', 'by win'),
                ]
            elif cur_item and int(cur_item.get('attachable_count') or 0) > 0:
                hints = [
                    ('A', 'attach all'), ('Enter', 'refresh'), ('n', 'new'), ('N', 'new win'),
                    ('R', 'reset SSH'), ('H', 'custom'), ('v', 'by win'),
                ]
            else:
                hints = [
                    ('Enter', 'refresh'), ('n', 'new'), ('N', 'new win'),
                    ('R', 'reset SSH'), ('H', 'custom'), ('v', 'by win'),
                ]
        elif cur_item and cur_kind in ('session', 'tab') and not cur_item.get('attached_here'):
            if cur_kind == 'tab':
                hints = [
                    ('Enter', 'attach…'), ('A', 'attach all'), ('Tab', 'all'), ('n', 'new'),
                    ('v', 'by win'),
                ]
            else:
                hints = [
                    ('Enter', 'attach…'), ('A', 'attach all'), ('Space', 'expand'), ('Tab', 'all'), ('n', 'new'),
                    ('e', 'rename'), ('x', 'kill'), ('v', 'by win'),
                ]
        elif cur_item and cur_kind == 'tab':
            hints = [
                ('Enter', 'jump'), ('m', 'move'), ('n', 'new'), ('Tab', 'all'), ('v', 'by win'),
            ]
        elif cur_item and cur_kind == 'session' and not cur_item.get('is_shpool'):
            hints = [
                ('Enter', 'jump'), ('Space', 'expand'), ('Tab', 'all'), ('n', 'new'), ('v', 'by win'),
            ]
        else:
            hints = [
                ('Enter', 'jump'), ('Space', 'expand'), ('Tab', 'all'), ('n', 'new'),
                ('m', 'move'), ('d', 'detach'), ('e', 'rename'), ('x', 'kill'),
                ('c', 'color'), ('v', 'by win'),
            ]
    elif st.view == 'hosts':
        h_items = st.filtered_hosts()
        cur_h = h_items[st.host_idx] if (h_items and 0 <= st.host_idx < len(h_items)) else None
        hints = [('Enter', 'select')]
        if cur_h is not None and bool(getattr(cur_h, 'can_wake', False)):
            hints.append(('w', 'wake'))
        hints.extend([
            ('c', 'custom'), ('/', 'filter'), ('R', 'reset SSH'),
            ('Esc', 'sessions' if st.return_to_tree else 'quit'),
        ])
    else:
        hints = [
            ('Enter', 'attach' if st.attach_target != 'new' else 'open'),
            ('o', 'new win'), ('n', 'new'), ('e', 'rename'),
            ('x', 'kill'), ('r', 'refresh'),
        ]
        if st.host_can_wake(st.host):
            hints.append(('w', 'wake'))
        hints.append(('Esc', 'back' if st.return_to_tree else 'hosts'))
    footer_lines = [f'{left_pad}{ln}' for ln in fit_footer_lines(hints, box_w, max_lines=max_footer_lines)]
    return (status_line, footer_lines)


def render_tui(st: kmux_tree.TuiState, cols: int, lines: int) -> str:
    sync_theme()
    if st.view == 'tabs':
        return render_tabs_tui(st, cols, lines)
    cols = max(24, cols)
    lines = max(10, lines)
    box_w = min(76, max(24, cols - 2))
    inner_w = box_w - 2
    left_pad = ' ' * max(0, (cols - box_w) // 2)

    header_line, header_btn_cols = _render_header(st, box_w, left_pad)
    active_filter = (
        st.tree_filter
        if st.view == 'tree'
        else (st.host_filter if st.view == 'hosts' else st.ws_filter)
    )
    show_filter = (st.mode == 'filter') or bool(active_filter)
    max_footer_lines = 2 if (st.view == 'tree' and lines >= 14) else 1
    overhead = 5 + max_footer_lines + (1 if show_filter else 0)
    body_h = max(3, min(48, lines - overhead))

    tree_visible_cnt = 0
    tree_row_btns: dict[int, list[tuple[str, int, int, dict[str, Any]]]] = {}
    if st.view == 'tree':
        card_rows, scroll_info, tree_visible_cnt, tree_row_btns = _render_tree_rows(st, inner_w, body_h)
    elif st.view == 'hosts':
        card_rows, scroll_info = _render_hosts_rows(st, inner_w, body_h)
    else:
        card_rows, scroll_info = _render_workspaces_rows(st, inner_w, body_h)

    actual_body = max(3, min(body_h, max(len(card_rows), 5)))
    while len(card_rows) < actual_body:
        card_rows.append(pad_box_line('', inner_w))
    card_rows = card_rows[:actual_body]

    if scroll_info:
        top_title = f' {scroll_info} '
        dashes_left = max(1, inner_w - vis_len(top_title) - 1)
        top_border = f'{left_pad}{FG_SURFACE1}╭{"─" * dashes_left}{FG_OVERLAY0}{top_title}{FG_SURFACE1}─╮{RST}'
    else:
        top_border = f'{left_pad}{FG_SURFACE1}╭{"─" * inner_w}╮{RST}'
    bot_border = f'{left_pad}{FG_SURFACE1}╰{"─" * inner_w}╯{RST}'

    filter_line = ''
    if show_filter:
        q_disp = truncate_plain(active_filter, max(4, box_w - 6))
        if st.mode == 'filter':
            filter_line = f'{left_pad}{FG_BLUE}{BOLD}/{RST} {FG_TEXT}{q_disp}{FG_MAUVE}▏{RST}'
        else:
            filter_line = f'{left_pad}{FG_OVERLAY0}/ {FG_SUBTEXT0}{q_disp}{RST}'

    status_line, footer_lines = _render_status_and_hints(
        st, box_w, left_pad, max_footer_lines=max_footer_lines,
    )

    total_h = 1 + (1 if show_filter else 0) + 1 + len(card_rows) + 1 + 1 + max_footer_lines
    top_blank = max(1, (lines - total_h) // 3)
    header_row = 1 + top_blank

    st.ui_buttons = {}
    for btn_name, (c_start, c_end) in header_btn_cols.items():
        st.ui_buttons[btn_name] = (header_row, c_start, c_end)
    st.ui_row_buttons = {}
    st.ui_row_map = {}
    if st.view == 'tree' and tree_visible_cnt > 0:
        first_card_row = header_row + (3 if show_filter else 2)
        first_item_row = first_card_row + (1 if st.snapshot_warning else 0)
        pad_w = len(left_pad)
        for off in range(tree_visible_cnt):
            st.ui_row_map[first_item_row + off] = st.tree_scroll + off
        for off, btns in tree_row_btns.items():
            t_row = first_item_row + off
            st.ui_row_buttons[t_row] = [
                (act, pad_w + 2 + x0, pad_w + 2 + x1, payload)
                for act, x0, x1, payload in btns
            ]
        st.ui_row_cols = (pad_w + 2, pad_w + box_w - 1)
        st.ui_chevron_cols = (pad_w + 6, pad_w + 8)
    else:
        st.ui_row_cols = (0, 0)
        st.ui_chevron_cols = (0, 0)

    out: list[str] = ['\033[H\033[2J']
    out.extend(['\r\n'] * top_blank)
    out.append(header_line + '\r\n')
    if show_filter:
        out.append(filter_line + '\r\n')
    out.append(top_border + '\r\n')
    for row in card_rows:
        out.append(f'{left_pad}{FG_SURFACE1}│{RST}{row}{FG_SURFACE1}│{RST}\r\n')
    out.append(bot_border + '\r\n')
    out.append(status_line + '\r\n')
    out.append('\r\n'.join(footer_lines))
    return ''.join(out)
