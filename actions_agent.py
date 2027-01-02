"""Generic AI agent TUI macro actions for kitty-mux (Cmd+A mode).

Provides screen-verified slash-command and prompt-prefix helpers for Vi-mode
terminal agent CLIs (such as Antigravity CLI) that render a horizontal-rule
prompt box (`> ...`) and parse CSI u Escape sequences (`\\x1b[27u`).
"""

from __future__ import annotations

from contextlib import suppress
import time
from typing import Any, Iterable

try:
    from kitty.fast_data_types import CURSOR_BEAM, CURSOR_BLOCK, add_timer, remove_timer
except ImportError:  # Outside Kitty (e.g. unit tests)
    CURSOR_BEAM = 2
    CURSOR_BLOCK = 1
    add_timer = remove_timer = None  # type: ignore[assignment]

# Unambiguous CSI u Escape (parsed unconditionally by Bubbletea v2 / Ultraviolet).
# Unlike raw '\x1b', '\x1b[27u' is self-delimiting and cannot coalesce with following
# keys (e.g. '\x1b' + 'G' -> Alt+G, leaving Insert mode active) over SSH/zmx.
_CSI_U_ESC = '\x1b[27u'

_SLASH_INSERT_WATCHERS: dict[int, int] = {}

_DEFAULT_PLACEHOLDER_SUFFIXES: tuple[str, ...] = (
    '(shift+tab to cycle)',
)
_EXTRA_PLACEHOLDER_PREFIXES: set[str] = set()
_EXTRA_PLACEHOLDER_SUFFIXES: set[str] = set()

_SIDE_PANEL_DIVIDERS = frozenset(('│', '┃'))


def register_placeholder_patterns(
    *,
    prefixes: Iterable[str] = (),
    suffixes: Iterable[str] = (),
) -> None:
    """Allow external plugins to register extra prompt placeholder prefixes/suffixes."""
    for item in prefixes:
        if item:
            _EXTRA_PLACEHOLDER_PREFIXES.add(str(item))
    for item in suffixes:
        if item:
            _EXTRA_PLACEHOLDER_SUFFIXES.add(str(item))


def _is_divider_line(text: str) -> bool:
    """Return True if `text` is a prompt horizontal divider (plain or with ctx label)."""
    s = text.strip()
    if len(s) < 4:
        return False
    if set(s) <= {'─', '━', '-'}:
        return True
    # Context divider may splice a label near the right end of the rule,
    # e.g. "────────────────────────────── ctx 12% ──".
    return (
        (s.startswith('────') and s.endswith('──'))
        or (s.startswith('━━━━') and s.endswith('━━'))
    )


def _find_side_panel_split(screen: Any, h: int, cols: int) -> tuple[int, str] | None:
    """Detect a full-height vertical pane divider by cell column.

    Reads `screen.line(y)` one row at a time because Kitty reuses a single
    mutable `Line` buffer across `screen.line()` calls.
    """
    if h < 4 or cols < 20:
        return None
    min_x = 10
    max_x = cols - 10
    if min_x >= max_x:
        return None

    anchor_rows = (0, h // 2, h - 1)
    candidates: set[tuple[int, str]] = set()
    for ry in anchor_rows:
        ln = screen.line(ry)
        is_str = isinstance(ln, str)
        limit = min(max_x, len(ln)) if is_str else max_x
        for x in range(min_x, limit):
            try:
                ch = ln[x]
            except Exception:
                break
            if ch in _SIDE_PANEL_DIVIDERS:
                candidates.add((x, ch))
    if not candidates:
        return None

    counts: dict[tuple[int, str], int] = {cand: 0 for cand in candidates}
    for y in range(h):
        ln = screen.line(y)
        for cand in candidates:
            x, ch = cand
            try:
                if ln[x] == ch:
                    counts[cand] += 1
            except Exception:
                continue

    threshold = max(4, int(h * 0.8))
    best: tuple[int, int, str] | None = None
    for (x, ch), count in counts.items():
        if count >= threshold:
            key = (count, -x, ch)
            if best is None or key > best:
                best = key
    if best is None:
        return None
    return -best[1], best[2]


def _split_line_at_cell(raw_line: Any, split_x: int, div_ch: str) -> tuple[str, str]:
    """Split a Kitty `Line` (or plain `str`) at cell column `split_x` holding `div_ch`."""
    text = raw_line if isinstance(raw_line, str) else str(raw_line)
    try:
        has_div = raw_line[split_x] == div_ch
    except Exception:
        has_div = False
    if not has_div:
        return '', text
    if isinstance(raw_line, str):
        return raw_line[:split_x], raw_line[split_x + 1:]
    prior = 0
    for cx in range(split_x):
        try:
            if raw_line[cx] == div_ch:
                prior += 1
        except Exception:
            break
    parts = text.split(div_ch, prior + 1)
    if len(parts) <= prior + 1:
        return '', text
    return div_ch.join(parts[:-1]), parts[-1]


def read_screen_panes(window: Any) -> tuple[list[str], list[str], int | None]:
    """Return `(left_lines, chat_lines, split_x)` for a Kitty window's screen.

    When an agent TUI's side panel is visible, `left_lines` holds the sidebar
    and `chat_lines` holds the right-hand chat pane. Otherwise returns
    `([], full_lines, None)`.
    """
    screen = getattr(window, 'screen', None)
    if screen is None:
        return [], [], None
    h = int(getattr(screen, 'lines', 0) or 0)
    cols = int(getattr(screen, 'columns', 0) or 0)
    if h <= 0:
        return [], [], None
    try:
        if cols <= 0:
            cols = max((len(str(screen.line(y))) for y in range(h)), default=0)
        split = _find_side_panel_split(screen, h, cols)
        if split is None:
            return [], [str(screen.line(y)) for y in range(h)], None
        split_x, div_ch = split
        left_lines: list[str] = []
        chat_lines: list[str] = []
        for y in range(h):
            left, right = _split_line_at_cell(screen.line(y), split_x, div_ch)
            left_lines.append(left)
            chat_lines.append(right)
        return left_lines, chat_lines, split_x
    except Exception:
        return [], [], None


def is_sidebar_focused(window: Any, left_lines: list[str], split_x: int | None) -> bool:
    """Return True if focus is currently in the left Agent View sidebar (split mode)."""
    if split_x is None or not left_lines:
        return False
    if 'alt+l chat' in left_lines[-1].lower():
        return True
    screen = getattr(window, 'screen', None)
    return (
        any('Agent View' in line for line in left_lines[:2])
        and screen is not None
        and not bool(getattr(screen, 'cursor_visible', True))
    )


def is_list_only_view(window: Any, lines: list[str], split_x: int | None) -> bool:
    """Return True if Agent View is showing list-only mode (no chat pane)."""
    if split_x is not None or len(lines) < 2:
        return False
    if not any('Agent View' in line for line in lines[:2]):
        return False
    if 'alt+l split' in lines[-1].lower():
        return True
    screen = getattr(window, 'screen', None)
    return screen is not None and not bool(getattr(screen, 'cursor_visible', True))


def extract_prompt_text(chat_lines: list[str]) -> str | None:
    """Return the trimmed text inside the prompt box ('>' .. divider), or None if not found."""
    h = len(chat_lines)
    if h <= 0:
        return None
    suffixes = _DEFAULT_PLACEHOLDER_SUFFIXES + tuple(_EXTRA_PLACEHOLDER_SUFFIXES)
    prefixes = tuple(_EXTRA_PLACEHOLDER_PREFIXES)
    for y in range(h - 1, 0, -1):
        stripped = chat_lines[y].strip()
        if stripped != '>' and not stripped.startswith('> '):
            continue
        if not _is_divider_line(chat_lines[y - 1]):
            continue
        lines = [stripped[1:].strip()]
        found_bottom = False
        for by in range(y + 1, min(h, y + 20)):
            bs = chat_lines[by].strip()
            if _is_divider_line(bs):
                found_bottom = True
                break
            if bs:
                lines.append(bs)
        if not found_bottom:
            continue
        non_empty = [line for line in lines if line]
        text = '\n'.join(non_empty).strip()
        flat = ' '.join(non_empty).strip()
        if len(non_empty) <= 3 and (
            (suffixes and flat.endswith(suffixes))
            or (prefixes and flat.startswith(prefixes))
        ):
            return ''
        return text
    return None


def _window_cursor_shape(window: Any) -> int:
    screen = getattr(window, 'screen', None)
    cursor = getattr(screen, 'cursor', None) if screen is not None else None
    return int(getattr(cursor, 'shape', 0) or 0)


def _window_cursor_visible(window: Any) -> bool:
    screen = getattr(window, 'screen', None)
    return bool(getattr(screen, 'cursor_visible', False)) if screen is not None else False


def run_agent_slash(boss: Any, target_window_id: int, slash_cmd: str) -> None:
    """Run a slash command (e.g. `/new`) in Vi mode, preserving any draft and re-entering Insert."""
    cmd = slash_cmd.strip()
    if not cmd:
        return
    prev_tid = _SLASH_INSERT_WATCHERS.pop(target_window_id, None)
    if prev_tid is not None and remove_timer is not None:
        with suppress(Exception):
            remove_timer(prev_tid)

    w = boss.window_id_map.get(target_window_id)
    if w is None or getattr(w, 'destroyed', False):
        return

    left_lines, chat_lines, split_x = read_screen_panes(w)
    list_only = is_list_only_view(w, chat_lines, split_x)
    sidebar_focused = is_sidebar_focused(w, left_lines, split_x)

    if list_only and cmd == '/new':
        initial_prompt = ''
        had_draft = False
        with suppress(Exception):
            w.write_to_child('n')
        initial_phase = 'WAIT_DONE'
    else:
        # Remember whether the user had an existing draft so we can restore it from
        # the global kill ring (populated by `ggdG`) after the command finishes,
        # without pasting stale kill-ring entries when the prompt was empty.
        initial_prompt = extract_prompt_text(chat_lines) or ''
        had_draft = bool(initial_prompt) and initial_prompt != cmd

        # If focus is in the split sidebar, switch to the chat pane via Alt+L first
        # so CSI-u Esc doesn't close the side panel.
        focus_prefix = '\x1bl' if sidebar_focused else ''

        with suppress(Exception):
            w.write_to_child(f'{focus_prefix}{_CSI_U_ESC}ggdGi{cmd}')
        initial_phase = 'WAIT_CMD'

    # 3-phase screen-verified watcher:
    #   WAIT_CMD:    Wait until prompt box displays `cmd` with visible CURSOR_BEAM,
    #                then send '\r'.
    #   WAIT_DONE:   Wait until cursor is visible in CURSOR_BLOCK with empty prompt,
    #                then restore any draft (`pGA`) or enter Insert (`i`).
    #   HOLD_INSERT: Recover from a delayed async Vim-mode reset back to Normal
    #                without re-pasting the draft.
    start_ts = time.monotonic()
    cmd_deadline = start_ts + 2.0
    watch_deadline = start_ts + 8.0
    expected_prompt = initial_prompt if had_draft else ''
    reenter_seq = f'{_CSI_U_ESC}GA' if had_draft else f'{_CSI_U_ESC}i'
    state: dict[str, Any] = {
        'phase': initial_phase,
        'last_send_ts': 0.0,
        'last_send_header': '',
        'waiting_for_beam': False,
        'beam_since': 0.0,
        'beam_resets': 0,
        'sends': 0,
    }

    def _stop(tid: int | None) -> None:
        if tid is not None:
            if _SLASH_INSERT_WATCHERS.get(target_window_id) == tid:
                _SLASH_INSERT_WATCHERS.pop(target_window_id, None)
            if remove_timer is not None:
                with suppress(Exception):
                    remove_timer(tid)

    def _tick(tid: int | None) -> None:
        now = time.monotonic()
        win = boss.window_id_map.get(target_window_id)
        if win is None or getattr(win, 'destroyed', False) or now > watch_deadline:
            _stop(tid)
            return
        shape = _window_cursor_shape(win)
        visible = _window_cursor_visible(win)
        left, chat, sx = read_screen_panes(win)
        header = chat[0].strip() if chat else ''
        prompt_text = extract_prompt_text(chat)

        if state['phase'] == 'WAIT_CMD':
            if now > cmd_deadline:
                _stop(tid)
                return
            if not visible or shape != CURSOR_BEAM:
                return
            if prompt_text == cmd or (prompt_text is not None and prompt_text.startswith(cmd + ' ')):
                state['phase'] = 'WAIT_DONE'
                with suppress(Exception):
                    win.write_to_child('\r')
            return

        if state['phase'] == 'WAIT_DONE':
            if (
                not visible
                or (sx is not None and 'Starting…' in header)
                or is_sidebar_focused(win, left, sx)
                or shape != CURSOR_BLOCK
                or prompt_text != ''
            ):
                return
            with suppress(Exception):
                win.write_to_child(f'{_CSI_U_ESC}pGA' if had_draft else f'{_CSI_U_ESC}i')
            state['phase'] = 'HOLD_INSERT'
            state['last_send_ts'] = now
            state['last_send_header'] = header
            state['waiting_for_beam'] = True
            state['sends'] = 1
            return

        # Phase 3: HOLD_INSERT
        settled_past_send = (now - state['last_send_ts']) >= 0.15
        if is_sidebar_focused(win, left, sx) or is_list_only_view(win, chat, sx):
            if settled_past_send:
                _stop(tid)
            return
        if not visible or (sx is not None and 'Starting…' in header):
            return
        if prompt_text is None:
            if settled_past_send:
                _stop(tid)
            return
        if prompt_text != expected_prompt:
            if not (had_draft and prompt_text == '' and state['waiting_for_beam']):
                _stop(tid)
                return

        if shape == CURSOR_BEAM:
            if state['waiting_for_beam']:
                state['waiting_for_beam'] = False
                state['beam_since'] = now
            if state['beam_resets'] >= 1 and (now - state['beam_since']) >= 0.4:
                _stop(tid)
            elif (now - state['beam_since']) >= 2.5:
                _stop(tid)
            return

        if shape != CURSOR_BLOCK or state['sends'] >= 4:
            if state['sends'] >= 4:
                _stop(tid)
            return

        was_waiting = state['waiting_for_beam']
        if was_waiting:
            header_changed = bool(header and header != state['last_send_header'])
            retry_delay = 0.15 if header_changed else 0.35
            if (now - state['last_send_ts']) < retry_delay:
                return

        with suppress(Exception):
            win.write_to_child(reenter_seq)
        if not was_waiting:
            state['beam_resets'] += 1
        state['sends'] += 1
        state['last_send_ts'] = now
        state['last_send_header'] = header
        state['waiting_for_beam'] = True

    if add_timer is not None:
        tid = add_timer(_tick, 0.03, True)
        _SLASH_INSERT_WATCHERS[target_window_id] = tid


def run_agent_prefix(boss: Any, target_window_id: int, prefix: str) -> None:
    """Prepend a token (e.g. `/grill-me`) at the start of the prompt and return to the end in Insert."""
    token = prefix.strip()
    if not token:
        return
    w = boss.window_id_map.get(target_window_id)
    if w is None or getattr(w, 'destroyed', False):
        return
    left_lines, _chat_lines, split_x = read_screen_panes(w)
    focus_prefix = '\x1bl' if is_sidebar_focused(w, left_lines, split_x) else ''
    with suppress(Exception):
        w.write_to_child(f'{focus_prefix}{_CSI_U_ESC}ggI{token} {_CSI_U_ESC}GA')


def handle_agent_slash(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    slash_cmd = ' '.join(args[2:]).strip() if len(args) > 2 else ''
    run_agent_slash(boss, target_window_id, slash_cmd)


def handle_agent_prefix(args: list[str], target_window_id: int, boss: Any, window: Any, tab: Any) -> None:
    prefix = ' '.join(args[2:]).strip() if len(args) > 2 else ''
    run_agent_prefix(boss, target_window_id, prefix)


HANDLERS: dict[str, Any] = {
    'agent_slash': handle_agent_slash,
    'agent_prefix': handle_agent_prefix,
}
