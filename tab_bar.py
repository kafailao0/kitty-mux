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
import subprocess
import sys
import threading
import time
from typing import Any

from kitty.fast_data_types import Screen, get_boss
from kitty.tab_bar import DrawData, ExtraData, TabBarData, as_rgb

from . import config as mux_config
from . import plugins as mux_plugins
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

_REMOTE_OS_CACHE: dict[str, str] = globals().get('_REMOTE_OS_CACHE', {})
_REMOTE_OS_INFLIGHT: set[str] = globals().get('_REMOTE_OS_INFLIGHT', set())
_REMOTE_OS_LOCK = threading.Lock()
_REMOTE_SESS_CWD_CACHE: dict[str, tuple[float, dict[str, str]]] = globals().get('_REMOTE_SESS_CWD_CACHE', {})
_REMOTE_SESS_CMD_CACHE: dict[str, dict[str, tuple[str, str]]] = globals().get('_REMOTE_SESS_CMD_CACHE', {})
_REMOTE_SESS_CWD_INFLIGHT: set[str] = globals().get('_REMOTE_SESS_CWD_INFLIGHT', set())
_REMOTE_SESS_CWD_LOCK = threading.Lock()
_REMOTE_SESS_CWD_TTL = 10.0


def get_cached_session_cwds(host: str) -> dict[str, str]:
    with _REMOTE_SESS_CWD_LOCK:
        entry = _REMOTE_SESS_CWD_CACHE.get(host)
        return dict(entry[1]) if entry is not None else {}


def get_cached_session_cmds(host: str) -> dict[str, tuple[str, str]]:
    with _REMOTE_SESS_CWD_LOCK:
        return dict(_REMOTE_SESS_CMD_CACHE.get(host) or {})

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


def _is_local_agent_running(window: Any) -> bool:
    """Return True if a local Kitty window is running a configured AI agent CLI."""
    if window is None or getattr(window, 'destroyed', False):
        return False
    child = getattr(window, 'child', None)
    if child is None:
        return False
    agent_cmds = {str(c) for c in (_sb_cfg().get('agent_commands') or ()) if c}
    if not agent_cmds:
        return False

    def _matches(argv: list[str] | tuple[str, ...] | None) -> bool:
        if not argv:
            return False
        base = os.path.basename(str(argv[0]))
        return base in agent_cmds

    for proc in getattr(child, 'foreground_processes', None) or ():
        if _matches(proc.get('cmdline')):
            return True
    return _matches(getattr(child, 'argv', None))


def _remote_session_cmd(host: str, sess: str) -> tuple[str, str] | None:
    if not host or not sess:
        return None
    with _REMOTE_SESS_CWD_LOCK:
        cached = _REMOTE_SESS_CMD_CACHE.get(host)
    if cached and sess in cached:
        return cached[sess]
    metrics = telemetry.get_host_telemetry(host)
    if isinstance(metrics, dict):
        scmds = metrics.get('session_cmds')
        if isinstance(scmds, dict) and sess in scmds:
            return scmds[sess]
    return None


def _is_remote_agent_cmd(comm: str, args: str, agent_cmds: set[str]) -> bool:
    if not agent_cmds:
        return False
    c_base = os.path.basename((comm or '').strip())
    if c_base in agent_cmds:
        return True
    tokens = (args or '').split()
    for tok in tokens:
        base = os.path.basename(tok.rstrip('/'))
        if base in agent_cmds:
            return True
        if '=' in tok:
            val = tok.split('=', 1)[1].strip()
            if val in agent_cmds or os.path.basename(val.rstrip('/')) in agent_cmds:
                return True
        for ac in agent_cmds:
            if f'/{ac}/' in tok:
                return True
    return False


def _effective_agent_status(window: Any) -> str:
    """Resolve effective agent_status for both local (with live process check) and remote panes."""
    if window is None or getattr(window, 'destroyed', False):
        return ''
    uv = getattr(window, 'user_vars', None) or {}
    st = (uv.get('agent_status') or '').strip()
    ctx = telemetry.detect_remote_context(window)
    if not ctx['host']:
        if _is_local_agent_running(window):
            return st if st in AGENT_ICONS else 'idle'
        return ''
    sess = (ctx.get('session') or '').strip()
    if sess:
        rcmd = _remote_session_cmd(ctx['host'], sess)
        if rcmd is not None:
            agent_cmds = {str(c) for c in (_sb_cfg().get('agent_commands') or ()) if c}
            if agent_cmds:
                if _is_remote_agent_cmd(rcmd[0], rcmd[1], agent_cmds):
                    return st if st in AGENT_ICONS else 'idle'
                # Foreground process is known and is not an agent (e.g. returned to shell)
                return ''
    return st if st in AGENT_ICONS else ''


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


_PIN_TITLE_COUNT_RE = re.compile(r'(?:·|\()([1-9][0-9]*[a-z]*|now)\)?$')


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
        if uv_a.get('kmux_aux_pane') != '1':
            if uv_a.get('shpool_session'):
                return aw
            has_managed_sibling = any(
                (getattr(w, 'user_vars', None) or {}).get('kmux_aux_pane') != '1'
                and bool((getattr(w, 'user_vars', None) or {}).get('shpool_session'))
                for w in live_ws
                if w is not aw
            )
            if not has_managed_sibling:
                return aw
    for w in live_ws:
        uv_w = getattr(w, 'user_vars', None) or {}
        if uv_w.get('kmux_aux_pane') == '1':
            continue
        if uv_w.get('shpool_session'):
            return w
    for w in live_ws:
        uv_w = getattr(w, 'user_vars', None) or {}
        if uv_w.get('kmux_aux_pane') == '1':
            continue
        if uv_w.get('remote_cwd') or uv_w.get('shpool_ws_id'):
            return w
    for w in live_ws:
        uv_w = getattr(w, 'user_vars', None) or {}
        if uv_w.get('kmux_aux_pane') != '1':
            return w
    return aw or live_ws[0]


def _tab_summary(tab: TabBarData) -> dict[str, Any]:
    tab_obj = _get_tab_obj(tab.tab_id)
    active_win = _primary_tab_window(tab_obj)
    ctx = telemetry.detect_remote_context(active_win)

    agent_icons: list[str] = []
    has_alert_agent = False
    has_unread_notif = False
    has_bell = False
    pin_icon = ''
    pin_badge = ''
    tab_badges: list[str] = []
    notify_priority = ''
    notify_suppress = False
    if tab_obj is not None:
        for w in tab_obj.windows:
            uv_w = getattr(w, 'user_vars', None) or {}
            if not pin_icon:
                pin_icon = (uv_w.get('pin_icon') or '').strip()
            if not pin_badge:
                pin_badge = (uv_w.get('pin_badge') or '').strip()
            tb = (uv_w.get('tab_badge') or '').strip()
            if tb and tb not in tab_badges:
                tab_badges.append(tb)
            np = (uv_w.get('notify_priority') or '').strip().lower()
            if np == 'high' or (np == 'low' and notify_priority != 'high'):
                notify_priority = np
            if (uv_w.get('notify_suppress') or '').strip() == '1':
                notify_suppress = True

            st = _effective_agent_status(w)
            if _in_shpool_attach_grace(w):
                if getattr(w, 'needs_attention', False):
                    with suppress(Exception):
                        w.needs_attention = False
                telemetry.clear_notification(w.id)
                if st in ('done', 'error'):
                    uv = getattr(w, 'user_vars', None)
                    if isinstance(uv, dict):
                        uv['agent_status'] = 'idle'
                    st = 'idle'
                if st in AGENT_ICONS:
                    agent_icons.append(AGENT_ICONS[st])
                continue
            if st in AGENT_ICONS:
                agent_icons.append(AGENT_ICONS[st])
            if st in ('done', 'needs_input', 'error'):
                has_alert_agent = True
            if st == 'running':
                if getattr(w, 'needs_attention', False):
                    with suppress(Exception):
                        w.needs_attention = False
                telemetry.clear_notification(w.id)
            else:
                if getattr(w, 'needs_attention', False):
                    has_bell = True
                if telemetry.get_notification(w.id) is not None:
                    has_unread_notif = True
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


def _schedule_tab_bar_redraw() -> None:
    mux_plugins.mark_tab_bars_dirty()


def _probe_remote_os_async(host: str) -> None:
    if not host or host == 'local':
        return
    with _REMOTE_OS_LOCK:
        if host in _REMOTE_OS_CACHE or host in _REMOTE_OS_INFLIGHT:
            return
        _REMOTE_OS_INFLIGHT.add(host)

    def _worker() -> None:
        from kitty_mux import ssh_util
        os_id = ''
        try:
            argv = ssh_util.ssh_argv(
                host,
                'sh -c \'os_id=""; [ -r /etc/os-release ] && os_id=$(awk -F= "/^ID=/{gsub(/[^a-zA-Z0-9._-]/, \\"\\", \\$2); print tolower(\\$2); exit}" /etc/os-release 2>/dev/null); [ -z "$os_id" ] && os_id=$(uname -s 2>/dev/null | tr "[:upper:]" "[:lower:]"); printf "%s\\n" "$os_id"\'',
                stdin_null=True,
                disable_tty=True,
                control_master_no=True,
                batch_mode=True,
                connect_timeout=2,
            )
            res = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=2.5,
                check=False,
            )
            if res.returncode == 0:
                os_id = (res.stdout.strip().splitlines()[0] if res.stdout.strip() else '').lower()
        except Exception:
            os_id = ''
        with _REMOTE_OS_LOCK:
            _REMOTE_OS_INFLIGHT.discard(host)
            if os_id:
                _REMOTE_OS_CACHE[host] = os_id
        if os_id:
            _schedule_tab_bar_redraw()

    threading.Thread(target=_worker, name=f'kitty-mux-os-probe-{host}', daemon=True).start()


def _probe_remote_session_cwds_async(host: str) -> None:
    if not host or host == 'local':
        return
    with _REMOTE_SESS_CWD_LOCK:
        if host in _REMOTE_SESS_CWD_INFLIGHT:
            return
        _REMOTE_SESS_CWD_INFLIGHT.add(host)

    def _worker() -> None:
        by_pid: dict[str, tuple[int, str]] = {}
        cmds: dict[str, tuple[str, str]] = {}
        probe_cmd = (
            'sh -c \''
            'PATH="$HOME/.local/bin:/usr/local/bin:/opt/homebrew/bin:$PATH"; '
            'ZMX=$(command -v zmx 2>/dev/null || true); '
            'if [ -n "$ZMX" ]; then '
            '  zout=$("$ZMX" list 2>/dev/null); '
            '  pairs=""; pids=""; '
            '  while IFS= read -r line; do '
            '    s=""; p=""; '
            '    for tok in $line; do '
            '      case "$tok" in name=*|session_name=*) s="${tok#*=}" ;; pid=*) p="${tok#pid=}" ;; esac; '
            '    done; '
            '    [ -n "$s" ] && [ -n "$p" ] || continue; '
            '    d=$(readlink "/proc/$p/cwd" 2>/dev/null || true); '
            '    [ -n "$d" ] && printf "CWD %s %s %s\\n" "$p" "$s" "$d"; '
            '    pairs="${pairs}${p}=${s} "; pids="${pids:+${pids},}${p}"; '
            '  done <<EOF\n$zout\nEOF\n'
            '  if [ -n "$pids" ]; then '
            '    ps --ppid "$pids" -o ppid=,comm=,args= 2>/dev/null | awk -v pairs="$pairs" "'
            'BEGIN{n=split(pairs,a,\\" \\"); for(i=1;i<=n;i++){split(a[i],kv,\\"=\\"); if(kv[1]!=\\"\\") map[kv[1]]=kv[2]}} '
            '{pp=\\$1; if((pp in map) && !(pp in seen)){seen[pp]=1; s=map[pp]; \\$1=\\"\\"; sub(/^ +/,\\"\\"); print \\"CMD \\" s \\" \\" \\$0}}"; '
            '  fi; '
            'else '
            '  for p in /proc/[0-9]*; do '
            '    [ -O "$p/environ" ] && [ -r "$p/environ" ] || continue; '
            '    s=$({ tr "\\0" "\\n" < "$p/environ"; } 2>/dev/null | sed -n "/^ZMX_SESSION=/{s///p;q;}"); '
            '    [ -n "$s" ] || continue; '
            '    d=$(readlink "$p/cwd" 2>/dev/null || true); '
            '    [ -n "$d" ] && printf "CWD %s %s %s\\n" "${p#/proc/}" "$s" "$d"; '
            '  done; '
            'fi'
            '\''
        )
        from kitty_mux import ssh_util
        try:
            argv = ssh_util.ssh_argv(
                host,
                probe_cmd,
                stdin_null=True,
                disable_tty=True,
                control_master_no=True,
                batch_mode=True,
                connect_timeout=2,
            )
            res = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    s_line = line.strip()
                    if s_line.startswith('CWD '):
                        parts = s_line[4:].split(None, 2)
                        if len(parts) == 3:
                            with suppress(ValueError):
                                pid = int(parts[0])
                                sess = parts[1].strip()
                                cwd = parts[2].strip()
                                if sess and cwd.startswith('/'):
                                    prev = by_pid.get(sess)
                                    if prev is None or pid < prev[0]:
                                        by_pid[sess] = (pid, cwd)
                    elif s_line.startswith('CMD '):
                        cparts = s_line[4:].split(None, 2)
                        if len(cparts) >= 2:
                            csess = cparts[0].strip()
                            ccomm = cparts[1].strip()
                            cargs = cparts[2].strip() if len(cparts) > 2 else ccomm
                            if csess and ccomm:
                                cmds[csess] = (ccomm, cargs)
        except Exception:
            pass
        cwds = {s: d for s, (_, d) in by_pid.items()}
        changed = False
        with _REMOTE_SESS_CWD_LOCK:
            _REMOTE_SESS_CWD_INFLIGHT.discard(host)
            prev_entry = _REMOTE_SESS_CWD_CACHE.get(host)
            prev_cwds = dict(prev_entry[1]) if prev_entry is not None else {}
            if cwds:
                merged = dict(prev_cwds)
                merged.update(cwds)
                changed = merged != prev_cwds
                _REMOTE_SESS_CWD_CACHE[host] = (time.monotonic(), merged)
                _REMOTE_SESS_CMD_CACHE[host] = cmds
            elif prev_entry is not None:
                # Keep previous known CWDs on transient SSH hiccup; retry after TTL
                _REMOTE_SESS_CWD_CACHE[host] = (time.monotonic(), prev_cwds)
        if changed:
            _schedule_tab_bar_redraw()

    threading.Thread(target=_worker, name=f'kitty-mux-cwd-probe-{host}', daemon=True).start()


def _resolve_remote_session_cwd(host: str, session: str) -> str | None:
    now = time.monotonic()
    with _REMOTE_SESS_CWD_LOCK:
        cached = _REMOTE_SESS_CWD_CACHE.get(host)
    if cached is not None:
        ts, cwds = cached
        if now - ts > _REMOTE_SESS_CWD_TTL:
            _probe_remote_session_cwds_async(host)
        found = cwds.get(session)
        if found:
            return found
    else:
        _probe_remote_session_cwds_async(host)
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
    if not os_id:
        with _REMOTE_OS_LOCK:
            os_id = _REMOTE_OS_CACHE.get(host, '')
        if not os_id:
            _probe_remote_os_async(host)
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


def _ensure_notification_hook() -> None:
    boss = get_boss()
    if boss is None:
        return
    nm = getattr(boss, 'notification_manager', None)
    if nm is None or getattr(nm, '_kitty_mux_notify_hook_rev', 0) >= 3:
        return
    orig = getattr(nm, '_kitty_mux_orig_notify_with_command', None) or nm.notify_with_command
    nm._kitty_mux_orig_notify_with_command = orig

    def _wrapped(cmd: Any, channel_id: int, *args: Any, **kwargs: Any) -> Any:
        win = boss.window_id_map.get(channel_id)
        only_when = getattr(cmd, 'only_when', None)
        is_always = (only_when == 'always') or (getattr(only_when, 'value', None) == 'always')
        if (
            win is not None
            and not getattr(win, 'is_focused', False)
            and _in_shpool_attach_grace(win)
            and not is_always
        ):
            return None
        res = orig(cmd, channel_id, *args, **kwargs)
        if res is not None:
            with suppress(Exception):
                if win is not None and not getattr(win, 'is_focused', False):
                    uv = getattr(win, 'user_vars', None) or {}
                    agent_st = (uv.get('agent_status') or '').strip()
                    if agent_st != 'running' and not _in_shpool_attach_grace(win):
                        title = getattr(cmd, 'title', '') or 'Notification'
                        body = getattr(cmd, 'body', '') or ''
                        telemetry.record_notification(channel_id, title, body, kind='osc99')
                        for tm in getattr(boss, 'all_tab_managers', ()):
                            with suppress(Exception):
                                tm.mark_tab_bar_dirty()
        return res

    nm.notify_with_command = _wrapped
    nm._kitty_mux_notify_hook_rev = 3


def _clear_focused_tab_alerts(os_window_id: int) -> None:
    boss = get_boss()
    if boss is None:
        return
    tm = boss.os_window_map.get(os_window_id)
    if tm is None:
        return
    active_tab = getattr(tm, 'active_tab', None)
    active_win = getattr(active_tab, 'active_window', None) if active_tab is not None else None
    if active_win is None or not getattr(active_win, 'is_focused', False):
        return
    telemetry.clear_tab_alerts(boss, active_tab, fallback_window=active_win, from_draw=True)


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


def _build_right_pills(os_window_id: int) -> list[tuple[list[tuple[str, int, bool]], int]]:
    """Build right-aligned pills sorted by order: built-in notify(10), sysstat(20) + plugins."""
    ordered_pills: list[tuple[int, int, list[tuple[str, int, bool]], int]] = []
    seq = 0
    boss = get_boss()

    # 0. Active keyboard mode indicator (order=5, left of notifications — matches tmux prefix badge)
    kb_mode = _active_keyboard_mode(os_window_id)
    if kb_mode:
        if kb_mode == 'prefix':
            mode_text = f'{ICON_PREFIX}'
        elif kb_mode == 'move_pane':
            mode_text = f'{ICON_PREFIX} move'
        else:
            mode_text = f'{ICON_PREFIX} {kb_mode}'
        ordered_pills.append((5, seq, [(mode_text, C_CRUST, True)], C_YELLOW))
        seq += 1

    # 1. Notification / agent summary pill (order=10)
    tm = boss.os_window_map.get(os_window_id) if boss is not None else None
    active_tab = getattr(tm, 'active_tab', None) if tm is not None else None
    active_win = getattr(active_tab, 'active_window', None) if active_tab is not None else None
    focused_tab_win_ids: set[int] = set()
    if active_tab is not None and active_win is not None and getattr(active_win, 'is_focused', False):
        focused_tab_win_ids = {w.id for w in getattr(active_tab, 'windows', ())}

    os_windows = [
        w
        for t in (getattr(tm, 'tabs', ()) if tm is not None else ())
        for w in getattr(t, 'windows', ())
    ]
    os_win_ids = {w.id for w in os_windows}
    suppressed_win_ids: set[int] = set()
    running = done = blocked = unfocused_blocked = errors = bells = 0
    for w in os_windows:
        st = _effective_agent_status(w)
        if _in_shpool_attach_grace(w):
            suppressed_win_ids.add(w.id)
            if getattr(w, 'needs_attention', False):
                with suppress(Exception):
                    w.needs_attention = False
            telemetry.clear_notification(w.id)
            if st == 'running':
                running += 1
            elif st in ('done', 'error'):
                uv = getattr(w, 'user_vars', None)
                if isinstance(uv, dict):
                    uv['agent_status'] = 'idle'
            continue
        if st == 'running':
            running += 1
            suppressed_win_ids.add(w.id)
            if getattr(w, 'needs_attention', False):
                with suppress(Exception):
                    w.needs_attention = False
            telemetry.clear_notification(w.id)
        elif st == 'done':
            done += 1
        elif st == 'needs_input':
            blocked += 1
            if w.id not in focused_tab_win_ids:
                unfocused_blocked += 1
        elif st == 'error':
            errors += 1
        if st != 'running' and getattr(w, 'needs_attention', False):
            bells += 1

    notifs = {
        wid: info
        for wid, info in telemetry.get_all_notifications().items()
        if wid in os_win_ids and wid not in suppressed_win_ids
    }

    alert_win_ids: set[int] = set(notifs.keys())
    for w in os_windows:
        if w.id not in suppressed_win_ids and _effective_agent_status(w) != 'running' and getattr(w, 'needs_attention', False):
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

    alert_count = len(alert_win_ids)
    has_alert = (done > 0 or unfocused_blocked > 0 or errors > 0 or alert_count > 0 or bells > 0)

    pill_text: str | None = None
    if notify_parts:
        pill_text = f'{ICON_BELL} {" ".join(notify_parts)}'
    elif alert_count > 0:
        pill_text = f'{ICON_BELL} {alert_count}'

    if pill_text is not None:
        if has_alert:
            ordered_pills.append((10, seq, [(pill_text, C_CRUST, True)], C_YELLOW))
        else:
            ordered_pills.append((10, seq, [(pill_text, C_TEXT, False)], C_SURFACE1))
        seq += 1

    win = _active_window_for_os_window(os_window_id)
    ctx = telemetry.detect_remote_context(win)
    remote_host = ctx['host']

    # 2. System Telemetry pill (order=20)
    metrics: dict[str, Any] | None = None
    if mux_config.feature_enabled('telemetry', True):
        telemetry.ensure_poller_started()
        metrics = telemetry.get_host_telemetry(remote_host)

        if metrics and metrics.get('ok'):
            cpu_pct = metrics.get('cpu_pct')
            ram_pct = metrics.get('ram_pct')
            disk_pct = metrics.get('disk_pct')
            c_fg, c_bold = _metric_style(cpu_pct)
            r_fg, r_bold = _metric_style(ram_pct)
            d_fg, d_bold = _metric_style(disk_pct)

            segs: list[tuple[str, int, bool]] = []
            if cpu_pct is not None:
                segs.append((f'{ICON_CPU} {cpu_pct}%', c_fg, c_bold))
            if ram_pct is not None:
                if segs:
                    segs.append((' ', C_TEXT, False))
                segs.append((f'{ICON_RAM} {ram_pct}%', r_fg, r_bold))
            if disk_pct is not None:
                if segs:
                    segs.append((' ', C_TEXT, False))
                segs.append((f'{ICON_DISK} {disk_pct}%', d_fg, d_bold))
            if segs:
                ordered_pills.append((20, seq, segs, C_SURFACE1))
                seq += 1
        else:
            ordered_pills.append((20, seq, [(f'{ICON_CPU} …', C_SUBTEXT0, False)], C_SURFACE1))
            seq += 1

    # 3. External plugin right-tray pills (~/.config/kitty/kitty_mux.d/*.py)
    pctx = _plugin_context(os_window_id, win, remote_host, metrics)
    for order, segs, bg in mux_plugins.collect_pills('get_right_pills', pctx):
        ordered_pills.append((order, seq, segs, bg))
        seq += 1

    ordered_pills.sort(key=lambda item: (item[0], item[1]))
    return [(segs, bg) for _, _, segs, bg in ordered_pills]


def _pill_width(segments: list[tuple[str, int, bool]]) -> int:
    return 2 + sum(len(text) for text, _, _ in segments)


def _draw_right_tray(screen: Screen, bar_bg: int, tab_end: int, os_window_id: int) -> None:
    pills = _build_right_pills(os_window_id)
    if not pills:
        return

    while pills:
        total_w = sum(_pill_width(segs) for segs, _ in pills) + max(0, len(pills) - 1)
        if screen.columns - total_w > tab_end + 1:
            break
        pills.pop(0)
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
    if index == 1 and not extra_data.for_layout:
        _ensure_notification_hook()
        _clear_focused_tab_alerts(draw_data.os_window_id)
        boss = get_boss()
        if boss is not None:
            mux_state.sync_tab_bar_filter(boss)

    bar_bg = _bar_bg(draw_data)

    active_win = _active_window_for_os_window(draw_data.os_window_id)
    boss_cur = get_boss()
    tm_cur = boss_cur.os_window_map.get(draw_data.os_window_id) if boss_cur is not None else None
    active_tab_obj = getattr(tm_cur, 'active_tab', None) if tm_cur is not None else None
    primary_win = _primary_tab_window(active_tab_obj) or active_win
    active_ctx = telemetry.detect_remote_context(primary_win)
    ws_meta = (
        (mux_state.get_workspace_for_window(active_win) if active_win is not None else None)
        or (mux_state.get_workspace_for_window(primary_win) if primary_win is not None else None)
        or mux_state.get_os_window_workspace(draw_data.os_window_id)
    )
    chip_host = ws_meta['host'] if ws_meta else active_ctx['host']
    chip_sname = (
        (ws_meta.get('session_name') or (f"{ws_meta['host']}:{ws_meta['ws_id']}" if ws_meta.get('ws_id') else ''))
        if ws_meta
        else None
    )
    kb_mode = _active_keyboard_mode(draw_data.os_window_id)
    chip_accent = (
        C_YELLOW
        if (kb_mode or (ws_meta and ws_meta.get('detached')))
        else _session_accent(chip_sname, chip_host)
    )

    # Far-left OS / workspace chip (+ optional external left chips) before tab 1
    if index == 1:
        left_segs, left_bg = _build_left_workspace_pill(draw_data.os_window_id, primary_win, active_ctx, kb_mode=kb_mode)
        _draw_solid_pill(screen, bar_bg, left_segs, left_bg)
        _draw_seg(screen, ' ', C_TEXT, bar_bg)
        metrics = telemetry.get_host_telemetry(active_ctx['host']) if mux_config.feature_enabled('telemetry', True) else None
        pctx = _plugin_context(draw_data.os_window_id, active_win, active_ctx['host'], metrics)
        left_ext = sorted(mux_plugins.collect_pills('get_left_pills', pctx), key=lambda item: item[0])
        for _order, segs, bg in left_ext:
            _draw_solid_pill(screen, bar_bg, segs, bg)
            _draw_seg(screen, ' ', C_TEXT, bar_bg)

    info = _tab_summary(tab)
    label = info['label']
    pin_icon = info.get('pin_icon') or ''
    pin_badge = info.get('pin_badge') or ''
    tab_badge = info.get('tab_badge') or ''
    notify_priority = info.get('notify_priority') or ''
    notify_suppress = bool(info.get('notify_suppress'))

    agent_str = info['agent_icons']
    extra_bits: list[str] = []
    if tab_badge:
        extra_bits.append(tab_badge)
    if info['is_zoomed']:
        extra_bits.append(ICON_ZOOM)

    raw_alert = (
        info['has_bell']
        or info['has_alert_agent']
        or info['has_unread_notif']
        or notify_priority == 'high'
        or (bool(pin_icon) and pin_badge in ('0m', 'now'))
    )
    is_alert = (not tab.is_active) and (not notify_suppress) and raw_alert

    if not pin_icon and not tab.is_active and tab.has_activity_since_last_focus and not raw_alert and not notify_suppress:
        extra_bits.append('●')

    extra = (' ' + ' '.join(extra_bits)) if extra_bits else ''
    suffix = f'{agent_str}{extra}'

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
    else:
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
                [
                    (f'{index}', C_CRUST, True),
                    (f' {label}{suffix} ', C_CRUST, False),
                ],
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

    _draw_seg(screen, ' ', C_TEXT, bar_bg)
    tab_end = screen.cursor.x

    if is_last and not extra_data.for_layout:
        _draw_right_tray(screen, bar_bg, tab_end, draw_data.os_window_id)

    return tab_end
