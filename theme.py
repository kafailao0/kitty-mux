"""Auto and manual Catppuccin Mocha (dark) / Latte (light) theming for kitty-mux.

Single source of truth:
  - Preference file (``~/.local/state/kitty/theme-pref``): ``auto``, ``dark``, or ``light``.
  - Effective mode file (``~/.cache/theme-mode``): ``dark`` or ``light`` (atomically written).

When the effective theme changes (startup, OS appearance change, or manual toggle),
kitty-mux updates:
  1. Kitty window/configured colors (loading ``dark-theme.auto.conf`` /
     ``light-theme.auto.conf`` when present, falling back to built-in Catppuccin RGBs).
  2. Optional Kitty custom shader groups via ``shader_event`` (``theme_dark`` / ``theme_light``).
  3. Live floating popup panels via their Kitty remote-control Unix sockets
     (``*-panel-rc-<kitty_pid>.sock``), waking currently visible panels with ``SIGUSR1``.
  4. The in-process ``tab_bar`` palette and any subscribed external plugins
     (``on_theme_change(boss, effective, pref)``).
  5. Active connected remote hosts by passively pushing ``~/.cache/theme-mode`` over
     an existing ``mux_bridge`` tunnel or SSH ``ControlMaster`` (never initiating cold
     SSH handshakes or waking offline hosts).
"""

from __future__ import annotations

from contextlib import suppress
import os
import re
import signal
import subprocess
import sys
import threading
import time
from typing import Any

from . import config as mux_config
from . import paths
from . import plugins as mux_plugins
from . import ssh_util

DARK = 'dark'
LIGHT = 'light'
AUTO = 'auto'
VALID_MODES = (DARK, LIGHT)
VALID_PREFS = (AUTO, DARK, LIGHT)

# Official Catppuccin Mocha (dark) and Catppuccin Latte (light) 26-color palettes.
PALETTE_HEX: dict[str, dict[str, int]] = {
    DARK: {
        'rosewater': 0xF5E0DC,
        'flamingo': 0xF2CDCD,
        'pink': 0xF5C2E7,
        'mauve': 0xCBA6F7,
        'red': 0xF38BA8,
        'maroon': 0xEBA0AC,
        'peach': 0xFAB387,
        'yellow': 0xF9E2AF,
        'green': 0xA6E3A1,
        'teal': 0x94E2D5,
        'sky': 0x89DCEB,
        'sapphire': 0x74C7EC,
        'blue': 0x89B4FA,
        'lavender': 0xB4BEFE,
        'text': 0xCDD6F4,
        'subtext1': 0xBAC2DE,
        'subtext0': 0xA6ADC8,
        'overlay2': 0x9399B2,
        'overlay1': 0x7F849C,
        'overlay0': 0x6C7086,
        'surface2': 0x585B70,
        'surface1': 0x45475A,
        'surface0': 0x313244,
        'base': 0x1E1E2E,
        'mantle': 0x181825,
        'crust': 0x11111B,
    },
    LIGHT: {
        'rosewater': 0xDC8A78,
        'flamingo': 0xDD7878,
        'pink': 0xEA76CB,
        'mauve': 0x8839EF,
        'red': 0xD20F39,
        'maroon': 0xE64553,
        'peach': 0xFE640B,
        'yellow': 0xDF8E1D,
        'green': 0x40A02B,
        'teal': 0x179299,
        'sky': 0x04A5E5,
        'sapphire': 0x209FB5,
        'blue': 0x1E66F5,
        'lavender': 0x7287FD,
        'text': 0x4C4F69,
        'subtext1': 0x5C5F77,
        'subtext0': 0x6C6F85,
        'overlay2': 0x7C7F93,
        'overlay1': 0x8C8FA1,
        'overlay0': 0x9CA0B0,
        'surface2': 0xACB0BE,
        'surface1': 0xBCC0CC,
        'surface0': 0xCCD0DA,
        'base': 0xEFF1F5,
        'mantle': 0xE6E9EF,
        'crust': 0xDCE0E8,
    },
}

# Built-in Kitty color maps (fallback when dark/light-theme.auto.conf are absent).
KITTY_COLORS_RGB: dict[str, dict[str, int]] = {
    DARK: {
        'foreground': 0xCDD6F4,
        'background': 0x1E1E2E,
        'selection_foreground': 0x1E1E2E,
        'selection_background': 0xF5E0DC,
        'cursor': 0xF5E0DC,
        'cursor_text_color': 0x1E1E2E,
        'url_color': 0xF5E0DC,
        'active_border_color': 0xB4BEFE,
        'inactive_border_color': 0x6C7086,
        'bell_border_color': 0xF9E2AF,
        'active_tab_foreground': 0x11111B,
        'active_tab_background': 0x89B4FA,
        'inactive_tab_foreground': 0xA6ADC8,
        'inactive_tab_background': 0x313244,
        'mark1_foreground': 0x1E1E2E,
        'mark1_background': 0x87B0F9,
        'mark2_foreground': 0x1E1E2E,
        'mark2_background': 0xCBA6F7,
        'mark3_foreground': 0x1E1E2E,
        'mark3_background': 0x74C7EC,
        'color0': 0x45475A,
        'color8': 0x585B70,
        'color1': 0xF38BA8,
        'color9': 0xF38BA8,
        'color2': 0xA6E3A1,
        'color10': 0xA6E3A1,
        'color3': 0xF9E2AF,
        'color11': 0xF9E2AF,
        'color4': 0x89B4FA,
        'color12': 0x89B4FA,
        'color5': 0xF5C2E7,
        'color13': 0xF5C2E7,
        'color6': 0x94E2D5,
        'color14': 0x94E2D5,
        'color7': 0xBAC2DE,
        'color15': 0xA6ADC8,
        'color16': 0xFAB387,
        'color17': 0xF5E0DC,
    },
    LIGHT: {
        'foreground': 0x4C4F69,
        'background': 0xEFF1F5,
        'selection_foreground': 0xEFF1F5,
        'selection_background': 0xDC8A78,
        'cursor': 0xDC8A78,
        'cursor_text_color': 0xEFF1F5,
        'url_color': 0xDC8A78,
        'active_border_color': 0x7287FD,
        'inactive_border_color': 0x9CA0B0,
        'bell_border_color': 0xDF8E1D,
        'active_tab_foreground': 0xEFF1F5,
        'active_tab_background': 0x1E66F5,
        'inactive_tab_foreground': 0x4C4F69,
        'inactive_tab_background': 0xCCD0DA,
        'mark1_foreground': 0xEFF1F5,
        'mark1_background': 0x7287FD,
        'mark2_foreground': 0xEFF1F5,
        'mark2_background': 0x8839EF,
        'mark3_foreground': 0xEFF1F5,
        'mark3_background': 0x209FB5,
        'color0': 0x5C5F77,
        'color8': 0x6C6F85,
        'color1': 0xD20F39,
        'color9': 0xD20F39,
        'color2': 0x40A02B,
        'color10': 0x40A02B,
        'color3': 0xDF8E1D,
        'color11': 0xDF8E1D,
        'color4': 0x1E66F5,
        'color12': 0x1E66F5,
        'color5': 0xEA76CB,
        'color13': 0xEA76CB,
        'color6': 0x179299,
        'color14': 0x179299,
        'color7': 0xACB0BE,
        'color15': 0xBCC0CC,
        'color16': 0xFE640B,
        'color17': 0xDC8A78,
    },
}

_KITTY_COLOR_KEYS: frozenset[str] = frozenset(KITTY_COLORS_RGB[DARK].keys()) | frozenset(
    f'color{i}' for i in range(256)
)
_HEX_RE = re.compile(r'^#([0-9a-fA-F]{6})\Z')
_PANEL_RC_RE_TMPL = r'^(.+)-panel-rc-{pid}\.sock\Z'
_REMOTE_SYNC_RETRY_SECONDS = 30.0
_SHADER_REASSERT_DELAY_SECONDS = 0.15
_CONFIG_RELOAD_HOOK_REV = 1
_THEME_PILL_DURATION_SECONDS = 1.5

_LOCK = threading.Lock()
_REMOTE_SYNCED: dict[str, str] = {}
_REMOTE_SYNC_INFLIGHT: set[str] = set()
_REMOTE_SYNC_RETRY_AFTER: dict[str, float] = {}
_LAST_APPLIED_EFFECTIVE: str = ''
_LAST_SYSTEM_THEME: str = ''
_LAST_LOCK_REASSERT_MONO: float = 0.0
_LAST_SHADER_OS_WINDOWS: set[int] = set()
_SHADER_REASSERT_TIMER_ID: int | None = None
_SHADER_REASSERT_TOKEN: object | None = None
_IN_CONFIG_RELOAD_SYNC: bool = False


def normalize_mode(val: str | None, default: str = DARK) -> str:
    s = str(val or '').strip().lower()
    if s in VALID_MODES:
        return s
    return default


def normalize_pref(val: str | None, default: str = AUTO) -> str:
    s = str(val or '').strip().lower()
    if s in VALID_PREFS:
        return s
    return default


def theme_mode_path() -> str:
    """Return path to the shared ``dark``/``light`` state file (default ``~/.cache/theme-mode``)."""
    override = (os.environ.get('KITTY_MUX_THEME_MODE_FILE') or '').strip()
    if override:
        return os.path.expanduser(override)
    xdg_cache = (os.environ.get('XDG_CACHE_HOME') or '').strip()
    base = os.path.expanduser(xdg_cache) if xdg_cache else os.path.expanduser('~/.cache')
    return os.path.join(base, 'theme-mode')


def theme_pref_path() -> str:
    """Return path to the persisted theme preference file (``auto``/``dark``/``light``)."""
    return paths.state_path('theme-pref')


def _atomic_write_text(path: str, text: str) -> bool:
    """Atomically write ``text`` to ``path`` if its current content differs."""
    try:
        with open(path, encoding='utf-8') as f:
            if f.read() == text:
                return False
    except OSError:
        pass
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f'{path}.{os.getpid()}.{threading.get_ident()}.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(text)
    os.replace(tmp, path)
    return True


def read_theme_mode(default: str = DARK) -> str:
    """Read current effective theme (``dark`` or ``light``) from ``theme_mode_path()``."""
    try:
        with open(theme_mode_path(), encoding='utf-8') as f:
            return normalize_mode(f.read(), default=default)
    except OSError:
        return default


def read_theme_mode_cached(cache: list[Any], default: str = DARK) -> tuple[str, bool]:
    """Read effective theme using a caller-owned 4-slot stat cache ``[path, mtime_ns, size, mode]``.

    Returns ``(mode, changed)`` where ``changed`` is True whenever the resolved mode
    differs from ``cache[3]`` (including on the first call when ``cache`` is empty).
    """
    path = theme_mode_path()
    try:
        st = os.stat(path)
        sig = (path, st.st_mtime_ns, st.st_size)
    except OSError:
        sig = (path, -1, -1)

    if len(cache) == 4 and (cache[0], cache[1], cache[2]) == sig:
        return (str(cache[3]), False)

    prev = str(cache[3]) if len(cache) == 4 else ''
    mode = default if sig[1] < 0 else read_theme_mode(default=default)
    cache[:] = [sig[0], sig[1], sig[2], mode]
    return (mode, mode != prev)


def write_theme_mode(mode: str) -> bool:
    """Atomically persist ``dark`` or ``light`` to ``theme_mode_path()``."""
    clean = normalize_mode(mode)
    with suppress(OSError):
        return _atomic_write_text(theme_mode_path(), clean + '\n')
    return False


def read_theme_pref(default: str = AUTO) -> str:
    """Read persisted theme preference (``auto``, ``dark``, or ``light``)."""
    try:
        with open(theme_pref_path(), encoding='utf-8') as f:
            return normalize_pref(f.read(), default=default)
    except OSError:
        return default


def write_theme_pref(pref: str) -> bool:
    """Atomically persist ``auto``, ``dark``, or ``light`` to ``theme_pref_path()``."""
    clean = normalize_pref(pref)
    with suppress(OSError):
        paths.ensure_state_dir()
        return _atomic_write_text(theme_pref_path(), clean + '\n')
    return False


def detect_system_theme_fast() -> str | None:
    """Detect OS color scheme via Kitty's in-process GLFW API (no subprocess).

    Returns ``'dark'``, ``'light'``, or ``None`` when unavailable or ``no_preference``.
    """
    try:
        from kitty import fast_data_types as fdt
        cur = fdt.glfw_get_system_color_theme()
        if isinstance(cur, str):
            norm = cur.strip().lower()
            if norm in VALID_MODES:
                return norm
            return None
        if cur == getattr(fdt, 'GLFW_COLOR_SCHEME_LIGHT', -999):
            return LIGHT
        if cur == getattr(fdt, 'GLFW_COLOR_SCHEME_DARK', -998):
            return DARK
    except Exception:
        pass
    return None


def detect_system_theme(default: str = DARK) -> str:
    """Detect current OS color scheme preference (``dark`` or ``light``)."""
    fast = detect_system_theme_fast()
    if fast is not None:
        return fast
    if sys.platform == 'darwin':
        try:
            res = subprocess.run(
                ['/usr/bin/defaults', 'read', '-g', 'AppleInterfaceStyle'],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=1.0,
                check=False,
            )
            if res.returncode == 0 and res.stdout.decode('utf-8', 'ignore').strip().lower() == 'dark':
                return DARK
            return LIGHT
        except Exception:
            pass
    return default


def resolve_effective_theme(pref: str | None = None, system_theme: str | None = None) -> str:
    """Resolve effective ``dark`` or ``light`` theme from preference and OS theme."""
    p = normalize_pref(pref if pref is not None else read_theme_pref())
    if p in VALID_MODES:
        return p
    return normalize_mode(system_theme if system_theme is not None else detect_system_theme())


def next_theme_pref(current_pref: str, system_theme: str) -> str:
    """Return next preference when cycling: auto -> opposite -> same (locked) -> auto."""
    p = normalize_pref(current_pref)
    sys_mode = normalize_mode(system_theme)
    opposite = LIGHT if sys_mode == DARK else DARK
    if p == AUTO:
        return opposite
    if p == opposite:
        return sys_mode
    return AUTO


def get_palette(mode: str | None = None) -> dict[str, int]:
    """Return the 26-color 24-bit integer RGB palette for ``mode`` (defaults to ``read_theme_mode()``)."""
    return PALETTE_HEX[normalize_mode(mode if mode is not None else read_theme_mode())]


def ansi_fg(rgb: int) -> str:
    return f'\033[38;2;{(rgb >> 16) & 0xFF};{(rgb >> 8) & 0xFF};{rgb & 0xFF}m'


def ansi_bg(rgb: int) -> str:
    return f'\033[48;2;{(rgb >> 16) & 0xFF};{(rgb >> 8) & 0xFF};{rgb & 0xFF}m'


def sync_ansi_globals(mod_globals: dict[str, Any], mode: str) -> None:
    """Update existing ``FG_<NAME>``, ``BG_<NAME>``, ``NAMED_FG``, and ``NAMED_BG`` entries in place."""
    pal = get_palette(mode)
    for name, rgb in pal.items():
        upper = name.upper()
        fg_key = f'FG_{upper}'
        bg_key = f'BG_{upper}'
        if fg_key in mod_globals:
            mod_globals[fg_key] = ansi_fg(rgb)
        if bg_key in mod_globals:
            mod_globals[bg_key] = ansi_bg(rgb)
    named_fg = mod_globals.get('NAMED_FG')
    if isinstance(named_fg, dict):
        for name in list(named_fg.keys()):
            if name in pal:
                named_fg[name] = ansi_fg(pal[name])
    named_bg = mod_globals.get('NAMED_BG')
    if isinstance(named_bg, dict):
        for name in list(named_bg.keys()):
            if name in pal:
                named_bg[name] = ansi_bg(pal[name])


def auto_theme_conf_path(mode: str, config_dir: str = '') -> str:
    """Return Kitty's ``dark-theme.auto.conf`` or ``light-theme.auto.conf`` path."""
    cdir = config_dir or mux_config.get_config_dir()
    fname = 'light-theme.auto.conf' if normalize_mode(mode) == LIGHT else 'dark-theme.auto.conf'
    return os.path.join(cdir, fname)


def parse_kitty_color_file(path: str) -> dict[str, int]:
    """Parse ``<color_key> #rrggbb`` entries from a Kitty theme config file."""
    out: dict[str, int] = {}
    try:
        with open(path, encoding='utf-8') as f:
            lines = f.readlines()
    except OSError:
        return out
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        parts = line.split(None, 2)
        if len(parts) < 2:
            continue
        key, val = parts[0].strip(), parts[1].strip()
        if key not in _KITTY_COLOR_KEYS:
            continue
        m = _HEX_RE.match(val)
        if m:
            out[key] = int(m.group(1), 16)
    return out


def kitty_colors_for_mode(mode: str, config_dir: str = '') -> dict[str, int]:
    """Return Kitty remote-control ``set-colors`` map (name -> 24-bit RGB int) for ``mode``."""
    clean = normalize_mode(mode)
    colors = dict(KITTY_COLORS_RGB[clean])
    conf = auto_theme_conf_path(clean, config_dir=config_dir)
    if os.path.isfile(conf):
        colors.update(parse_kitty_color_file(conf))
    return colors


def theme_pill_spec(pref: str, effective: str) -> tuple[str, str]:
    """Return ``(label, palette_color)`` for the transient tab-bar theme indicator pill."""
    p = normalize_pref(pref)
    eff = normalize_mode(effective)
    if p == AUTO:
        return (f'\uf042 Auto ({eff.title()})', 'mauve')
    if eff == LIGHT:
        return ('\uf185 Light (manual)', 'blue')
    return ('\uf186 Dark (manual)', 'lavender')


def _fire_shader_event(boss: Any, clean: str) -> None:
    if boss is None or getattr(boss, 'shutting_down', False):
        return
    fn = getattr(boss, 'shader_event', None)
    if callable(fn):
        with suppress(Exception):
            fn(f'theme_{clean}', 'all')
        return
    with suppress(Exception):
        boss.combine(f'shader_event theme_{clean} all')


def apply_shader_event(boss: Any, effective: str, *, reassert: bool = True) -> None:
    """Notify Kitty custom shader pipelines of the active theme.

    When ``reassert`` is True, also schedules a single debounced re-fire after
    ``_SHADER_REASSERT_DELAY_SECONDS`` so rapid same-frame theme toggles or config
    reloads always settle on the final shader group (Kitty lets stop/last-change
    interact within a single frame).
    """
    global _SHADER_REASSERT_TIMER_ID, _SHADER_REASSERT_TOKEN
    if boss is None:
        return
    clean = normalize_mode(effective)
    _fire_shader_event(boss, clean)
    if not reassert:
        return

    token = object()
    with _LOCK:
        old_tid = _SHADER_REASSERT_TIMER_ID
        _SHADER_REASSERT_TIMER_ID = None
        _SHADER_REASSERT_TOKEN = token
    if old_tid is not None:
        with suppress(Exception):
            from kitty.fast_data_types import remove_timer
            remove_timer(old_tid)

    mod_name = __name__

    def _on_reassert(_tid: int = 0) -> None:
        mod = sys.modules.get(mod_name)
        if mod is None or getattr(mod, '_SHADER_REASSERT_TOKEN', None) is not token:
            return
        with mod._LOCK:
            if mod._SHADER_REASSERT_TOKEN is not token:
                return
            mod._SHADER_REASSERT_TIMER_ID = None
        mod._fire_shader_event(boss, clean)

    with suppress(Exception):
        from kitty.fast_data_types import add_timer
        tid = add_timer(_on_reassert, _SHADER_REASSERT_DELAY_SECONDS, False)
        with _LOCK:
            if _SHADER_REASSERT_TOKEN is token:
                _SHADER_REASSERT_TIMER_ID = tid


def _on_config_reloaded(boss: Any) -> None:
    """Re-assert active theme shader (and manual color lock) after any Kitty config reload."""
    global _IN_CONFIG_RELOAD_SYNC
    if boss is None or _IN_CONFIG_RELOAD_SYNC:
        return
    _IN_CONFIG_RELOAD_SYNC = True
    try:
        pref = read_theme_pref()
        if pref in VALID_MODES:
            # Raw SIGUSR1 / load_config_file reloads *.auto.conf, which can drop a manual lock.
            apply_theme(
                boss,
                pref=None,
                apply_kitty_colors=True,
                notify=False,
                hosts=None,
                force_remote=False,
            )
            return
        sys_fast = detect_system_theme_fast()
        with _LOCK:
            last_eff = _LAST_APPLIED_EFFECTIVE
        effective = (
            resolve_effective_theme(pref, system_theme=sys_fast)
            if sys_fast is not None
            else (last_eff or read_theme_mode())
        )
        apply_shader_event(boss, effective)
    finally:
        _IN_CONFIG_RELOAD_SYNC = False


def install_config_reload_hook(boss: Any) -> None:
    """Wrap ``boss.apply_new_options`` so SIGUSR1 / config reloads restore event-gated theme shaders."""
    if boss is None or not callable(getattr(boss, 'apply_new_options', None)):
        return
    orig = getattr(boss, '_kitty_mux_orig_apply_new_options', None)
    if orig is None:
        orig = boss.apply_new_options
        boss._kitty_mux_orig_apply_new_options = orig
    if getattr(boss, '_kitty_mux_theme_reload_hook_rev', 0) == _CONFIG_RELOAD_HOOK_REV:
        return
    mod_name = __name__

    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        res = orig(*args, **kwargs)
        with suppress(Exception):
            mod = sys.modules.get(mod_name)
            fn = getattr(mod, '_on_config_reloaded', None) if mod is not None else _on_config_reloaded
            if callable(fn):
                fn(boss)
        return res

    boss.apply_new_options = _wrapped
    boss._kitty_mux_theme_reload_hook_rev = _CONFIG_RELOAD_HOOK_REV


def sync_shader_for_os_windows(boss: Any) -> None:
    """Ensure newly opened OS windows receive the active ``theme_*`` shader event."""
    if boss is None:
        return
    cur_ids = {
        int(ow_id)
        for ow_id in (getattr(boss, 'os_window_map', None) or {}).keys()
    }
    with _LOCK:
        effective = _LAST_APPLIED_EFFECTIVE or read_theme_mode()
        new_ids = cur_ids - _LAST_SHADER_OS_WINDOWS
        _LAST_SHADER_OS_WINDOWS.intersection_update(cur_ids)
        _LAST_SHADER_OS_WINDOWS.update(new_ids)
    if new_ids:
        apply_shader_event(boss, effective)


def panel_launch_overrides(config_dir: str = '') -> list[str]:
    """Return ``['-o', 'key=#rrggbb', ...]`` flags when a manual theme override is active."""
    if read_theme_pref() == AUTO:
        return []
    colors = kitty_colors_for_mode(read_theme_mode(), config_dir=config_dir)
    flags: list[str] = []
    for k in ('background', 'foreground', 'cursor'):
        if k in colors:
            flags.extend(['-o', f'{k}=#{colors[k]:06x}'])
    return flags


def _panel_bg_matches(data: str, expected_hex: str) -> bool:
    for line in (data or '').splitlines():
        if line.startswith('background'):
            parts = line.split()
            if len(parts) >= 2:
                return parts[1].strip().lower() == expected_hex.lower()
    return False


def sync_panel_rc_when_ready(rc_sock: str, *, config_dir: str = '', timeout: float = 3.0) -> None:
    """Wait briefly for a newly launched panel's RC socket and push active manual theme colors."""
    if not rc_sock or read_theme_pref() == AUTO:
        return

    def _worker() -> None:
        from . import panel_proto
        deadline = time.monotonic() + max(0.4, float(timeout))
        applied_once = False
        while time.monotonic() < deadline:
            if read_theme_pref() == AUTO:
                return
            mode = read_theme_mode()
            colors = kitty_colors_for_mode(mode, config_dir=config_dir)
            want_bg = f"#{colors.get('background', 0x1E1E2E):06x}"
            if panel_proto.probe_rc_sock(rc_sock, timeout=0.1):
                cur = panel_proto.send_panel_rc(rc_sock, 'get-colors', no_response=False, timeout=0.25)
                has_win = bool(cur and cur.get('ok') and isinstance(cur.get('data'), str) and cur['data'])
                if has_win:
                    if not applied_once or not _panel_bg_matches(cur['data'], want_bg):
                        res = panel_proto.send_panel_rc(
                            rc_sock,
                            'set-colors',
                            {'colors': colors, 'all': True, 'configured': True},
                            no_response=False,
                            timeout=0.3,
                        )
                        if res and res.get('ok'):
                            applied_once = True
                            # Re-verify briefly in case Kitty's *.auto.conf applies right after startup.
                            time.sleep(0.25)
                            continue
                    else:
                        return
            time.sleep(0.05)

    threading.Thread(target=_worker, name='kitty-mux-panel-theme-init', daemon=True).start()


def sync_floating_panels(
    effective: str,
    *,
    kitty_pid: int | None = None,
    config_dir: str = '',
    colors: dict[str, int] | None = None,
) -> int:
    """Push theme colors to live floating popup panels and redraw visible ones."""
    from . import panel_proto

    kpid = int(kitty_pid or os.getpid())
    sdir = paths.state_dir()
    if not os.path.isdir(sdir):
        return 0
    pat = re.compile(_PANEL_RC_RE_TMPL.format(pid=kpid))
    color_map = colors if colors is not None else kitty_colors_for_mode(effective, config_dir=config_dir)
    updated = 0
    try:
        entries = os.listdir(sdir)
    except OSError:
        return 0
    for name in entries:
        m = pat.match(name)
        if not m:
            continue
        kind_prefix = m.group(1)
        rc_sock = os.path.join(sdir, name)
        if not panel_proto.probe_rc_sock(rc_sock, timeout=0.15):
            continue
        res = panel_proto.send_panel_rc(
            rc_sock,
            'set-colors',
            {'colors': color_map, 'all': True, 'configured': True},
            no_response=True,
            timeout=0.3,
        )
        if res is not None:
            updated += 1
        # Only signal currently visible panels so hidden persistent panels stay asleep
        # (they already reload & redraw via SIGUSR1 the next time they are shown).
        visible_flag = os.path.join(sdir, f'{kind_prefix}-panel-visible-{kpid}')
        pid_file = os.path.join(sdir, f'{kind_prefix}-panel-{kpid}.pid')
        if os.path.exists(visible_flag) and os.path.isfile(pid_file):
            with suppress(OSError, ValueError):
                with open(pid_file, encoding='utf-8') as pf:
                    panel_pid = int(pf.read().strip())
                if panel_pid > 0:
                    os.kill(panel_pid, signal.SIGUSR1)
    return updated


def sync_remote_hosts(hosts: set[str], effective: str, *, force: bool = False) -> None:
    """Passively push ``~/.cache/theme-mode`` to connected remote hosts without blocking."""
    clean = normalize_mode(effective)
    now = time.monotonic()
    targets: list[str] = []
    with _LOCK:
        for h in sorted(hosts):
            if not h or ssh_util.is_local_host(h) or not ssh_util.is_valid_host(h):
                continue
            if h in _REMOTE_SYNC_INFLIGHT:
                continue
            if not force and _REMOTE_SYNCED.get(h) == clean:
                continue
            if not force and now < _REMOTE_SYNC_RETRY_AFTER.get(h, 0.0):
                continue
            _REMOTE_SYNC_INFLIGHT.add(h)
            targets.append(h)

    if not targets:
        return

    remote_cmd = (
        'mkdir -p ~/.cache && '
        f"printf '%s\\n' {clean} > ~/.cache/.theme-mode.tmp.$$ && "
        'mv -f ~/.cache/.theme-mode.tmp.$$ ~/.cache/theme-mode'
    )

    def _push_one(host: str) -> None:
        ok = False
        try:
            res = ssh_util.run_remote_cmd(host, remote_cmd, timeout=3.0, mux_only=True)
            ok = res.returncode == 0
        except Exception:
            ok = False
        with _LOCK:
            _REMOTE_SYNC_INFLIGHT.discard(host)
            if ok:
                _REMOTE_SYNCED[host] = clean
                _REMOTE_SYNC_RETRY_AFTER.pop(host, None)
            else:
                _REMOTE_SYNC_RETRY_AFTER[host] = time.monotonic() + _REMOTE_SYNC_RETRY_SECONDS

    for host in targets:
        threading.Thread(
            target=_push_one,
            args=(host,),
            name=f'kitty-mux-theme-sync-{host}',
            daemon=True,
        ).start()


def _apply_kitty_colors(boss: Any, effective: str, config_dir: str) -> None:
    if boss is None:
        return
    conf = auto_theme_conf_path(effective, config_dir=config_dir)
    if os.path.isfile(conf):
        with suppress(Exception):
            win = getattr(boss, 'active_window', None)
            if win is None:
                all_w = list(getattr(boss, 'all_windows', ()) or ())
                win = all_w[0] if all_w else None
            if win is not None and callable(getattr(boss, 'call_remote_control', None)):
                boss.call_remote_control(win, ('set-colors', '--all', '--configured', conf))
                return
    with suppress(Exception):
        colors = kitty_colors_for_mode(effective, config_dir=config_dir)
        args = ['--all', '--configured'] + [f'{k}=#{v:06x}' for k, v in colors.items()]
        win = getattr(boss, 'active_window', None)
        if win is not None and callable(getattr(boss, 'call_remote_control', None)):
            boss.call_remote_control(win, ('set-colors', *args))


def apply_theme(
    boss: Any,
    pref: str | None = None,
    *,
    system_is_dark: bool | None = None,
    apply_kitty_colors: bool = True,
    notify: bool = False,
    hosts: set[str] | None = None,
    force_remote: bool = False,
) -> tuple[str, str]:
    """Apply and propagate theme preference (``auto``/``dark``/``light``) across local & remote."""
    global _LAST_APPLIED_EFFECTIVE, _LAST_SYSTEM_THEME

    if pref is not None:
        eff_pref = normalize_pref(pref)
        write_theme_pref(eff_pref)
    else:
        eff_pref = read_theme_pref()

    if system_is_dark is not None:
        sys_theme = DARK if system_is_dark else LIGHT
    else:
        sys_theme = detect_system_theme()

    effective = resolve_effective_theme(eff_pref, sys_theme)
    changed_file = write_theme_mode(effective)
    config_dir = mux_config.get_config_dir()

    with _LOCK:
        prev_effective = _LAST_APPLIED_EFFECTIVE
        _LAST_APPLIED_EFFECTIVE = effective
        _LAST_SYSTEM_THEME = sys_theme
        if boss is not None:
            _LAST_SHADER_OS_WINDOWS.clear()
            _LAST_SHADER_OS_WINDOWS.update(
                int(ow_id) for ow_id in (getattr(boss, 'os_window_map', None) or {}).keys()
            )

    if boss is not None:
        if apply_kitty_colors:
            _apply_kitty_colors(boss, effective, config_dir)
        apply_shader_event(boss, effective)
        with suppress(Exception):
            from . import tab_bar
            tab_bar.sync_theme(effective, force=True)
        mux_plugins.mark_tab_bars_dirty(boss)

        kpid = os.getpid()
        color_map = kitty_colors_for_mode(effective, config_dir=config_dir)
        threading.Thread(
            target=sync_floating_panels,
            kwargs={'effective': effective, 'kitty_pid': kpid, 'config_dir': config_dir, 'colors': color_map},
            name='kitty-mux-theme-panels',
            daemon=True,
        ).start()

        if hosts is not None:
            sync_remote_hosts(hosts, effective, force=force_remote or changed_file or (prev_effective != effective))

        if prev_effective != effective or changed_file or pref is not None:
            mux_plugins.dispatch_lifecycle('on_theme_change', boss, effective, eff_pref)

        if notify:
            pill_text, pill_color = theme_pill_spec(eff_pref, effective)
            shown = False
            with suppress(Exception):
                from . import tab_bar
                tab_bar.show_transient_pill(
                    pill_text,
                    color=pill_color,
                    duration=_THEME_PILL_DURATION_SECONDS,
                    boss=boss,
                )
                shown = True
            if not shown:
                label = f'Auto ({effective.title()})' if eff_pref == AUTO else f'{effective.title()} (manual)'
                mux_plugins.notify(boss, 'Theme', label)

    return (eff_pref, effective)


def sync_on_load(boss: Any, hosts: set[str] | None = None) -> tuple[str, str]:
    """Synchronize theme state on Kitty startup or reload without overriding Kitty auto colors unless locked."""
    pref = read_theme_pref()
    return apply_theme(
        boss,
        pref=None,
        apply_kitty_colors=(pref in VALID_MODES),
        notify=False,
        hosts=hosts,
        force_remote=False,
    )


def sync_system_theme(boss: Any, *, hosts: set[str] | None = None) -> tuple[str, str] | None:
    """Poll Kitty's in-process OS theme as a lightweight fallback for missed watcher events."""
    cur = detect_system_theme_fast()
    if cur is None:
        return None
    return handle_os_color_scheme_change(
        boss,
        cur == DARK,
        hosts=hosts,
        check_window_mismatch=False,
    )


def handle_os_color_scheme_change(
    boss: Any,
    is_dark: bool,
    *,
    hosts: set[str] | None = None,
    check_window_mismatch: bool = True,
) -> tuple[str, str]:
    """Respond to Kitty's ``on_color_scheme_preference_change`` event."""
    global _LAST_LOCK_REASSERT_MONO
    pref = read_theme_pref()
    real_sys = detect_system_theme_fast()
    sys_theme = real_sys if real_sys is not None else (DARK if is_dark else LIGHT)
    target_effective = resolve_effective_theme(pref, sys_theme)
    now = time.monotonic()
    with _LOCK:
        prev_sys = _LAST_SYSTEM_THEME
        prev_eff = _LAST_APPLIED_EFFECTIVE
        recently_reasserted = (now - _LAST_LOCK_REASSERT_MONO) < 0.5
    win_mismatch = (
        check_window_mismatch
        and (pref in VALID_MODES)
        and ((DARK if is_dark else LIGHT) != target_effective)
        and not recently_reasserted
    )
    if prev_sys == sys_theme and prev_eff == target_effective and not win_mismatch:
        # Kitty fires on_color_scheme_preference_change once per window; deduplicate bursts.
        return (pref, prev_eff)
    reassert = (pref in VALID_MODES) and (win_mismatch or prev_sys != sys_theme)
    if reassert:
        with _LOCK:
            _LAST_LOCK_REASSERT_MONO = now
    # In auto mode, Kitty already loaded dark/light-theme.auto.conf; in manual mode, re-assert lock.
    return apply_theme(
        boss,
        pref=None,
        system_is_dark=(sys_theme == DARK),
        apply_kitty_colors=reassert,
        notify=False,
        hosts=hosts,
        force_remote=False,
    )


def cycle_theme(boss: Any, *, hosts: set[str] | None = None) -> tuple[str, str]:
    """Cycle theme preference: auto -> opposite -> same (manual lock) -> auto."""
    cur_pref = read_theme_pref()
    sys_theme = detect_system_theme()
    nxt = next_theme_pref(cur_pref, sys_theme)
    return apply_theme(
        boss,
        pref=nxt,
        system_is_dark=(sys_theme == DARK),
        apply_kitty_colors=True,
        notify=True,
        hosts=hosts,
        force_remote=True,
    )
