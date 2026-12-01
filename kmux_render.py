"""Catppuccin Mocha TUI rendering for kmux (sessions tree, hosts picker, workspaces list, and Spotlight tab finder)."""

from __future__ import annotations

import re
from typing import Any

from . import kmux_tree
from . import state as shpool_state
from . import tui_term

RST = tui_term.RST
BOLD = tui_term.BOLD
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


def fit_footer(hints: list[tuple[str, str]], max_w: int) -> str:
    sep = f' {FG_SURFACE1}·{RST} '
    sep_w = 3
    parts: list[str] = []
    used = 0
    for key, desc in hints:
        piece_w = vis_len(key) + 1 + vis_len(desc)
        needed = piece_w if not parts else sep_w + piece_w
        if used + needed > max_w:
            if not parts:
                parts.append(f'{FG_OVERLAY0}{truncate_plain(f"{key} {desc}", max_w)}{RST}')
            break
        parts.append(f'{FG_LAVENDER}{BOLD}{key}{RST} {FG_OVERLAY0}{desc}{RST}')
        used += needed
    return sep.join(parts)


def render_tabs_tui(st: kmux_tree.TuiState, cols: int, lines: int) -> str:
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

    max_body = max(3, min(10, lines - 6))
    body_h = max(3, min(max_body, max(n_filt, 3)))
    if st.tabs_idx < st.tabs_scroll:
        st.tabs_scroll = st.tabs_idx
    elif st.tabs_idx >= st.tabs_scroll + body_h:
        st.tabs_scroll = st.tabs_idx - body_h + 1
    st.tabs_scroll = max(0, min(st.tabs_scroll, max(0, n_filt - body_h)))

    count_str = f' {n_filt}/{total} ' if st.tabs_query.strip() else f' {total} tabs '
    dashes_left = max(1, inner_w - vis_len(count_str) - 1)
    top_border = f'{left_pad}{FG_SURFACE1}╭{"─" * dashes_left}{FG_OVERLAY0}{count_str}{FG_SURFACE1}─╮{RST}'
    div_border = f'{left_pad}{FG_SURFACE1}├{"─" * inner_w}┤{RST}'
    bot_border = f'{left_pad}{FG_SURFACE1}╰{"─" * inner_w}╯{RST}'

    prompt_prefix = f' {FG_MAUVE}{BOLD}\uf002{RST}  {FG_SUBTEXT0}goto tab:{RST} '
    q_avail = max(4, inner_w - vis_len(prompt_prefix) - 2)
    q_disp = st.tabs_query[-q_avail:] if len(st.tabs_query) > q_avail else st.tabs_query
    search_row = pad_box_line(f'{prompt_prefix}{FG_TEXT}{BOLD}{q_disp}{FG_MAUVE}▏{RST}', inner_w)

    body_rows: list[str] = []
    if not filtered:
        body_rows.append(pad_box_line(f' {FG_OVERLAY0}No matching tabs{RST}', inner_w))
    else:
        visible = filtered[st.tabs_scroll : st.tabs_scroll + body_h]
        for off, tab in enumerate(visible):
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
            prefix_icon = f'{pin} ' if pin else ''
            badge_str = f' {badge}' if badge else ''
            show_title = bool(
                title
                and title.lower() != label.lower()
                and not pin
                and title not in ('bash', 'zsh', 'fish', 'sh', 'ssh')
            )

            name_fg = f'{bg}{FG_TEXT}{BOLD}' if selected else f'{bg}{FG_TEXT}'
            icon_styled = f'{bg}{FG_LAVENDER}{prefix_icon}{RST}' if prefix_icon else ''
            badge_styled = f'{bg}{FG_YELLOW}{BOLD}{badge_str}{RST}' if badge_str else ''
            used_w = vis_len(prefix_icon) + vis_len(badge_str)
            rem_w = max(4, left_budget - used_w)

            if show_title and rem_w > vis_len(label) + 5:
                lbl_t = truncate_plain(label, rem_w)
                t_avail = rem_w - vis_len(lbl_t) - 3
                title_t = truncate_plain(title, t_avail) if t_avail >= 3 else ''
                if title_t:
                    left_styled = f'{icon_styled}{name_fg}{lbl_t}{RST}{bg}{FG_OVERLAY0} · {title_t}{RST}{badge_styled}'
                else:
                    left_styled = f'{icon_styled}{name_fg}{lbl_t}{RST}{badge_styled}'
            else:
                lbl_t = truncate_plain(label, rem_w)
                left_styled = f'{icon_styled}{name_fg}{lbl_t}{RST}{badge_styled}'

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


def _render_header(st: kmux_tree.TuiState, box_w: int, left_pad: str) -> str:
    pill = f'{BG_MAUVE}{FG_CRUST}{BOLD} kmux {RST}'
    target_badge = f' → {st.attach_target_label}' if st.attach_target_label else ''
    if st.view == 'tree':
        right_styled = f'{FG_YELLOW}{kmux_tree.ICON_SYNC} syncing…{RST}' if st.remote_syncing else ''
        max_title = max(4, box_w - vis_len(pill) - vis_len(right_styled) - 2)
        raw_tree_t = 'Sessions · by window' if st.group_by == 'window' else 'Sessions'
        title = f'{FG_TEXT}{BOLD}{truncate_plain(raw_tree_t, max_title)}{RST}'
    elif st.view == 'hosts':
        right_label = f'{len(st.hosts)} host{"s" if len(st.hosts) != 1 else ""}'
        right_styled = f'{FG_OVERLAY0}{right_label}{RST}'
        max_title = max(4, box_w - vis_len(pill) - vis_len(right_styled) - 2)
        title = f'{FG_TEXT}{BOLD}{truncate_plain(f"Select Host{target_badge}", max_title)}{RST}'
    else:
        if st.ws_loading:
            right_styled = f'{FG_YELLOW}loading…{RST}'
        elif st.ws_error is not None:
            right_styled = f'{FG_RED}error{RST}'
        else:
            cnt = len(st.workspaces)
            right_styled = f'{FG_OVERLAY0}{cnt} workspace{"s" if cnt != 1 else ""}{RST}'
        max_title = max(4, box_w - vis_len(pill) - vis_len(right_styled) - 2)
        title = f'{FG_MAUVE}{BOLD}{truncate_plain(f"{st.host}{target_badge}", max_title)}{RST}'

    hdr_left = f'{pill} {title}'
    gap = max(1, box_w - vis_len(hdr_left) - vis_len(right_styled))
    return f'{left_pad}{hdr_left}{" " * gap}{right_styled}'


def _render_tree_row(item: dict[str, Any], selected: bool, inner_w: int) -> str:
    bg = BG_SURFACE0 if selected else ''
    pointer = f'{FG_MAUVE}{BOLD}▸{RST}' if selected else ' '
    kind = item.get('kind')
    avail = inner_w - 4

    if kind == 'window_header':
        wn = item.get('win_num', 1)
        cur_tag = ' (current)' if item.get('is_current') else ''
        left_t = f'▾ {kmux_tree.ICON_WIN} Window {wn}{cur_tag}'
        right_t = '[K/J] reorder'
        lfg = f'{FG_BLUE}{BOLD}' if selected else f'{FG_SUBTEXT0}{BOLD}'
        if avail >= vis_len(left_t) + vis_len(right_t) + 2:
            mid_gap = max(2, avail - vis_len(left_t) - vis_len(right_t))
            rfg = f'{FG_TEAL}' if selected else FG_OVERLAY0
            row = f' {pointer} {bg}{lfg}{left_t}{bg}{" " * mid_gap}{rfg}{right_t}{RST}'
        else:
            row = f' {pointer} {bg}{lfg}{truncate_plain(left_t, avail)}{RST}'
        return pad_box_line(row, inner_w, bg=bg)

    if kind == 'host_header':
        h_name = item.get('host', '')
        h_disp = kmux_tree.display_host(h_name)
        os_ic = item.get('os_icon') or kmux_tree.os_icon_for_host(h_name)
        left_t = f'▾ {os_ic} {h_disp}' if os_ic else f'▾ {h_disp}'
        right_t = '[n] new'
        lfg = f'{FG_BLUE}{BOLD}' if selected else f'{FG_SUBTEXT0}{BOLD}'
        if avail >= vis_len(left_t) + vis_len(right_t) + 2:
            mid_gap = max(2, avail - vis_len(left_t) - vis_len(right_t))
            rfg = f'{FG_TEAL}' if selected else FG_OVERLAY0
            row = f' {pointer} {bg}{lfg}{left_t}{bg}{" " * mid_gap}{rfg}{right_t}{RST}'
        else:
            row = f' {pointer} {bg}{lfg}{truncate_plain(left_t, avail)}{RST}'
        return pad_box_line(row, inner_w, bg=bg)

    if kind == 'other_host':
        left_t = '+ Other host…'
        right_t = '[H] connect'
        lfg = f'{FG_TEAL}{BOLD}' if selected else FG_TEAL
        if avail >= vis_len(left_t) + vis_len(right_t) + 2:
            mid_gap = max(2, avail - vis_len(left_t) - vis_len(right_t))
            row = f' {pointer} {bg}{lfg}{left_t}{bg}{" " * mid_gap}{FG_OVERLAY0}{right_t}{RST}'
        else:
            row = f' {pointer} {bg}{lfg}{truncate_plain(left_t, avail)}{RST}'
        return pad_box_line(row, inner_w, bg=bg)

    if kind == 'tab':
        t_num = int(item.get('tab_idx') or 0) + 1
        t_title = (item.get('title') or '').strip()
        t_cwd = (item.get('cwd') or '').strip()
        t_pc = int(item.get('panes_count') or 1)
        t_act = bool(item.get('is_active'))
        indent = '      '
        inner_avail = max(10, avail - len(indent))
        right_bits: list[str] = []
        if t_cwd and t_cwd != t_title and inner_avail >= 30:
            right_bits.append(truncate_plain(t_cwd, min(20, max(8, inner_avail // 3))))
        if t_pc > 1:
            right_bits.append(f'{kmux_tree.ICON_PANES} {t_pc}')
        right_plain = '  '.join(right_bits)
        act_mark = f' {FG_GREEN}●' if t_act else ''
        act_w = 2 if t_act else 0
        num_str = f'{t_num} '
        title_max = max(6, inner_avail - len(num_str) - vis_len(right_plain) - act_w - 2)
        title_t = truncate_plain(t_title, title_max)
        mid_gap = max(2, inner_avail - len(num_str) - vis_len(title_t) - vis_len(right_plain) - act_w)
        tfg = f'{FG_TEXT}{BOLD}' if (selected or t_act) else FG_SUBTEXT0
        row = (
            f' {pointer} {bg}{indent}{FG_OVERLAY0}{num_str}{bg}{tfg}{title_t}{bg}'
            f'{" " * mid_gap}{FG_OVERLAY0}{right_plain}{bg}{act_mark}{RST}'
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
    label_max = max(8, inner_avail - right_total_w - 2)
    label_t = truncate_plain(s_label, label_max)
    mid_gap = max(2, inner_avail - vis_len(label_t) - right_total_w)
    row = (
        f' {pointer} {bg}{indent}{FG_OVERLAY0}{exp_glyph} {bg}{dot} {bg}{nfg}{label_t}{bg}'
        f'{" " * mid_gap}{FG_OVERLAY0}{meta_cnt}{bg}{badge_fg}{badge_str}{RST}'
    )
    return pad_box_line(row, inner_w, bg=bg)


def _render_tree_rows(st: kmux_tree.TuiState, inner_w: int, body_h: int) -> tuple[list[str], str]:
    card_rows: list[str] = []
    if st.tree_error:
        head = truncate_plain(f'Failed to query Kitty windows: {st.tree_error}', inner_w - 2)
        card_rows.append(pad_box_line(f' {FG_RED}{BOLD}{head}{RST}', inner_w))
        return (card_rows, '')

    eff_body_h = body_h
    if st.snapshot_warning:
        warn_txt = truncate_plain(f'⚠ {st.snapshot_warning}', inner_w - 2)
        card_rows.append(pad_box_line(f' {FG_YELLOW}{BOLD}{warn_txt}{RST}', inner_w))
        eff_body_h = max(2, body_h - 1)

    t_items = st.filtered_tree()
    st.tree_idx = max(0, min(st.tree_idx, max(0, len(t_items) - 1)))
    if st.tree_idx < st.tree_scroll:
        st.tree_scroll = st.tree_idx
    elif st.tree_idx >= st.tree_scroll + eff_body_h:
        st.tree_scroll = st.tree_idx - eff_body_h + 1
    st.tree_scroll = max(0, min(st.tree_scroll, max(0, len(t_items) - eff_body_h)))
    visible = t_items[st.tree_scroll : st.tree_scroll + eff_body_h]
    scroll_info = f'{st.tree_scroll + 1}-{st.tree_scroll + len(visible)}/{len(t_items)}' if len(t_items) > eff_body_h else ''

    for offset, item in enumerate(visible):
        card_rows.append(_render_tree_row(item, (st.tree_scroll + offset) == st.tree_idx, inner_w))
    return (card_rows, scroll_info)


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
        hint = truncate_plain('Press r to retry · R to reset SSH · Esc for hosts', inner_w - 2)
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


def _render_status_and_hints(st: kmux_tree.TuiState, box_w: int, left_pad: str) -> tuple[str, str]:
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
        parts: list[str] = []
        for winfo in st.move_targets[:9]:
            wn = winfo['win_num']
            lbl = truncate_plain(winfo['label'], 14)
            cur_tag = '*' if winfo.get('is_current') else ''
            parts.append(f'{FG_LAVENDER}{BOLD}[{wn}]{RST} {FG_TEXT if cur_tag else FG_SUBTEXT0}{lbl}{cur_tag}{RST}')
        parts.append(f'{FG_TEAL}{BOLD}[n]{RST} {FG_TEAL}new{RST}')
        status_line = f'{left_pad}{FG_SUBTEXT0}Move session to: {RST}' + '  '.join(parts)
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
        hints = [('1-9', 'window'), ('n', 'new win'), ('Esc', 'cancel')]
    elif st.mode == 'move_tab':
        hints = [('1-9', 'pick'), ('←/→', 'select'), ('Enter', 'move'), ('Esc', 'cancel')]
    elif st.mode == 'pick_color':
        hints = [('←/→', 'choose'), ('Enter', 'apply'), ('Esc', 'cancel')]
    elif st.view == 'tree':
        if st.group_by == 'window':
            hints = [
                ('Enter', 'jump'), ('K/J', 'reorder'), ('Space/l', 'expand'),
                ('m', 'move'), ('v', 'by host'), ('c', 'color'), ('d', 'detach'),
            ]
        else:
            hints = [
                ('Enter', 'jump'), ('Space/l', 'expand'), ('m', 'move'),
                ('v', 'by win'), ('c', 'color'), ('d', 'detach'), ('x', 'kill'),
            ]
    elif st.view == 'hosts':
        hints = [
            ('Enter', 'select'), ('c', 'custom'), ('/', 'filter'), ('R', 'reset SSH'),
            ('Esc', 'sessions' if st.return_to_tree else 'quit'),
        ]
    else:
        hints = [
            ('Enter', 'attach' if st.attach_target != 'new' else 'open'),
            ('o', 'new win'), ('n', 'new'), ('e', 'rename'),
            ('x', 'kill'), ('r', 'refresh'), ('Esc', 'hosts'),
        ]
    return (status_line, f'{left_pad}{fit_footer(hints, box_w)}')


def render_tui(st: kmux_tree.TuiState, cols: int, lines: int) -> str:
    if st.view == 'tabs':
        return render_tabs_tui(st, cols, lines)
    cols = max(24, cols)
    lines = max(10, lines)
    box_w = min(76, max(24, cols - 2))
    inner_w = box_w - 2
    left_pad = ' ' * max(0, (cols - box_w) // 2)

    header_line = _render_header(st, box_w, left_pad)
    active_filter = (
        st.tree_filter
        if st.view == 'tree'
        else (st.host_filter if st.view == 'hosts' else st.ws_filter)
    )
    show_filter = (st.mode == 'filter') or bool(active_filter)
    overhead = 6 + (1 if show_filter else 0)
    body_h = max(3, min(18, lines - overhead))

    if st.view == 'tree':
        card_rows, scroll_info = _render_tree_rows(st, inner_w, body_h)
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

    status_line, footer_line = _render_status_and_hints(st, box_w, left_pad)

    total_h = 1 + (1 if show_filter else 0) + 1 + len(card_rows) + 1 + 1 + 1
    top_blank = max(1, (lines - total_h) // 3)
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
    out.append(footer_line)
    return ''.join(out)
