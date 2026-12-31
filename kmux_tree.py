"""Workspace tree model, SSH host discovery, per-host remote cache, and bounded passive probing for kmux (P1-6 / S-3)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait as cf_wait
from contextlib import suppress
from dataclasses import dataclass
import glob
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.parse

from . import config as mux_config
from . import json_store as mux_json_store
from . import manifest as mux_manifest
from . import mux as shpool_mux
from . import panel_proto
from . import paths as mux_paths
from . import registry as mux_registry
from . import remote_context as mux_remote_ctx
from . import ssh_util as mux_ssh_util
from . import state as shpool_state
from . import tab_model

ICON_TABS = '\U000f04e9'      # 󰓩
ICON_PANES = '\uebc8'         # 
ICON_WIN = '\uf2d0'           # 
ICON_SYNC = '\U000f0450'      # 󰑐
ICON_DETACHED = '\U000f0338'  # 󰌸
ICON_OWNER = '\U000f0004'     # 󰀄
ICON_REMOTE = '\U000f08c0'    # 󰣀
ICON_LOCAL_FALLBACK = '\U000f0322'  # 󰌢
ICON_BELL = '\U000f009a'      # 󰂚
ICON_MUTED = '\U000f009b'     # 󰂛
ICON_ZOOM = '\U000f004c'      # 󰁌

AGENT_ICONS: dict[str, str] = tab_model.AGENT_ICONS

_SHELL_TITLE_RE = tab_model.SHELL_TITLE_RE
_USER_HOST_TITLE_RE = tab_model.USER_HOST_TITLE_RE
_CMD_PATH_TITLE_RE = tab_model.CMD_PATH_TITLE_RE
_PIN_TITLE_COUNT_RE = tab_model.PIN_TITLE_COUNT_RE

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

REMOTE_WS_CACHE_TTL = 60.0
SESSION_CWDS_CACHE_TTL = 3600.0
MAX_PASSIVE_PROBE_WORKERS = 6


def _sb_cfg() -> dict[str, Any]:
    return tab_model.statusbar_config()


def display_host(host: str) -> str:
    return tab_model.display_host(host)


def _path_workspace_patterns() -> list[re.Pattern[str]]:
    return tab_model.compile_path_workspace_patterns()


def workspace_or_dir(path: str | None) -> str:
    """Resolve a path to a configured workspace match, `~`, or directory basename (via `tab_model`)."""
    return tab_model.workspace_or_dir(path)


def is_meaningful_app_title(title: str, local_cwd: str | None = None) -> bool:
    """Return True iff `title` is a meaningful application title rather than shell/path boilerplate."""
    return tab_model.is_meaningful_app_title(title, local_cwd)


def short_cwd(path: str) -> str:
    p = (path or '').strip()
    if not p:
        return ''
    parts = [seg for seg in p.split('/') if seg]
    if not parts:
        return '/'
    if len(parts) >= 2 and parts[0] in ('home', 'Users'):
        rel = parts[2:]
        if not rel:
            return '~'
        return '~/' + '/'.join(rel[-2:])
    return '/'.join(parts[-2:]) if len(parts) > 1 else parts[0]


def detect_local_os_icon() -> str:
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
                        raw = line.split('=', 1)[1].strip().strip('"').strip("'")
                        id_like = [tok.lower() for tok in raw.split() if tok]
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


ICON_LOCAL = detect_local_os_icon()


def os_icon_for_host(host: str, os_id: str = '') -> str:
    if host == 'local' or shpool_state.is_local_host(host):
        return ICON_LOCAL
    oid = (os_id or '').strip().lower()
    if oid:
        if oid in REMOTE_OS_ICONS:
            return REMOTE_OS_ICONS[oid]
        for key, icon in REMOTE_OS_ICONS.items():
            if key in oid:
                return icon
    hlow = (host or '').strip().lower()
    for key, icon in REMOTE_OS_ICONS.items():
        if key in hlow:
            return icon
    return ICON_REMOTE


# --- SSH host discovery ---

@dataclass
class HostEntry:
    alias: str
    hostname: str = ''
    user: str = ''
    port: str = ''
    can_wake: bool = False

    @property
    def subtitle(self) -> str:
        target = self.hostname if (self.hostname and self.hostname != self.alias) else ''
        if self.user and target:
            base = f'{self.user}@{target}'
        elif self.user:
            base = f'{self.user}@{self.alias}'
        else:
            base = target
        if self.port and self.port != '22':
            return f'{base}:{self.port}' if base else f':{self.port}'
        return base


def _split_ssh_directive(line: str) -> tuple[str, str]:
    s = line.strip()
    if not s or s.startswith('#'):
        return ('', '')
    m = re.match(r'^([A-Za-z][A-Za-z0-9]*)\s*(?:=|\s+)\s*(.+)$', s)
    if not m:
        return ('', '')
    return (m.group(1).lower(), m.group(2).strip())


def _parse_ssh_config_file(
    path: str,
    entries: dict[str, HostEntry],
    order: list[str],
    visited: set[str],
) -> None:
    real = os.path.realpath(path)
    if real in visited:
        return
    visited.add(real)
    ssh_dir = os.path.expanduser('~/.ssh')
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            lines = f.readlines()
    except OSError:
        return
    current_aliases: list[str] = []
    for line in lines:
        key, val = _split_ssh_directive(line)
        if not key:
            continue
        if key == 'include':
            for raw_pat in val.split():
                pat = os.path.expanduser(raw_pat.strip('"').strip("'"))
                if not os.path.isabs(pat):
                    pat = os.path.join(ssh_dir, pat)
                for matched in sorted(glob.glob(pat)):
                    if os.path.isfile(matched):
                        _parse_ssh_config_file(matched, entries, order, visited)
        elif key == 'host':
            current_aliases = []
            for tok in val.split():
                tok = tok.strip('"').strip("'")
                if not tok or any(ch in tok for ch in '*?!'):
                    continue
                if tok not in entries:
                    entries[tok] = HostEntry(alias=tok)
                    order.append(tok)
                current_aliases.append(tok)
        elif key == 'match':
            current_aliases = []
        elif current_aliases:
            clean_val = val.strip('"').strip("'")
            if key == 'hostname':
                for a in current_aliases:
                    if not entries[a].hostname:
                        entries[a].hostname = clean_val
            elif key == 'user':
                for a in current_aliases:
                    if not entries[a].user:
                        entries[a].user = clean_val
            elif key == 'port':
                for a in current_aliases:
                    if not entries[a].port:
                        entries[a].port = clean_val


def discover_ssh_hosts() -> list[HostEntry]:
    entries: dict[str, HostEntry] = {}
    order: list[str] = []
    if shpool_mux.find_local_zmx():
        local_name = socket.gethostname().split('.', 1)[0] or 'this machine'
        entries[shpool_mux.LOCAL_HOST_ALIAS] = HostEntry(
            alias=shpool_mux.LOCAL_HOST_ALIAS,
            hostname=f'{local_name} (this machine)',
            user=os.environ.get('USER') or '',
        )
        order.append(shpool_mux.LOCAL_HOST_ALIAS)
    _parse_ssh_config_file(os.path.expanduser('~/.ssh/config'), entries, order, set())
    for a in order:
        if not shpool_mux.is_local_host(a):
            entries[a].can_wake = bool(shpool_mux.is_wol_host(a))
    return [entries[a] for a in order]


def known_ssh_hosts() -> set[str]:
    return {e.alias for e in discover_ssh_hosts()}


# --- Per-host remote workspace cache (P1-6) ---

def load_remote_ws_cache_detailed(
    *,
    now: float | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str], dict[str, float]]:
    """Load remote workspace cache expiring each host independently by its own ``fetched_at``."""
    try:
        data = mux_json_store.read_json(mux_paths.remote_ws_cache_path())
        if not isinstance(data, dict):
            return ({}, {}, {})
        cur_now = time.time() if now is None else float(now)
        ws_out: dict[str, list[dict[str, Any]]] = {}
        os_out: dict[str, str] = {}
        fetched_out: dict[str, float] = {}
        for host, entry in data.items():
            if not isinstance(entry, dict):
                continue
            raw_ts = entry.get('fetched_at')
            if raw_ts is None:
                raw_ts = entry.get('ts')
            ts = float(raw_ts or 0.0)
            rows = entry.get('workspaces')
            oid = (entry.get('os_id') or '').strip().lower()
            h_str = str(host)
            if oid:
                os_out[h_str] = oid
            if isinstance(rows, list) and ts > 0.0 and (cur_now - ts) <= REMOTE_WS_CACHE_TTL:
                ws_out[h_str] = rows
                fetched_out[h_str] = ts
        return (ws_out, os_out, fetched_out)
    except Exception:
        return ({}, {}, {})


def load_remote_ws_cache() -> tuple[dict[str, list[dict[str, Any]]], dict[str, str]]:
    ws_out, os_out, _ = load_remote_ws_cache_detailed()
    return (ws_out, os_out)


def load_cached_manifest_tabs() -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Load cached `(host, ws_id) -> tabs` from remote-ws-cache as stale-while-revalidate CWD fallback."""
    out: dict[tuple[str, str], list[dict[str, Any]]] = {}
    try:
        data = mux_json_store.read_json(mux_paths.remote_ws_cache_path())
        if not isinstance(data, dict):
            return out
        for host, entry in data.items():
            if not isinstance(entry, dict):
                continue
            rows = entry.get('workspaces')
            if not isinstance(rows, list):
                continue
            h_str = str(host)
            for ws in rows:
                if not isinstance(ws, dict):
                    continue
                wid = str(ws.get('id') or '').strip()
                tabs = ws.get('tabs')
                if wid and isinstance(tabs, list):
                    out[(h_str, wid)] = tabs
    except Exception:
        pass
    return out


def load_session_cwds_cache(
    *,
    now: float | None = None,
) -> tuple[dict[str, dict[str, str]], dict[str, float]]:
    """Load cached per-host live zmx ``session_cwds`` maps with independent per-host TTL."""
    try:
        data = mux_json_store.read_json(mux_paths.remote_ws_cache_path())
        if not isinstance(data, dict):
            return ({}, {})
        cur_now = time.time() if now is None else float(now)
        cwds_out: dict[str, dict[str, str]] = {}
        fetched_out: dict[str, float] = {}
        for host, entry in data.items():
            if not isinstance(entry, dict):
                continue
            raw_cwds = entry.get('session_cwds')
            if not isinstance(raw_cwds, dict) or not raw_cwds:
                continue
            raw_ts = entry.get('cwds_fetched_at')
            if raw_ts is None:
                raw_ts = entry.get('fetched_at')
            if raw_ts is None:
                raw_ts = entry.get('ts')
            ts = float(raw_ts or 0.0)
            if ts <= 0.0 or (cur_now - ts) > SESSION_CWDS_CACHE_TTL:
                continue
            clean_map: dict[str, str] = {}
            for sk, sv in raw_cwds.items():
                sk_s = str(sk or '').strip()
                sv_s = mux_remote_ctx.sanitize_cwd(sv)
                if sk_s and sv_s:
                    clean_map[sk_s] = sv_s
            if clean_map:
                h_str = str(host)
                cwds_out[h_str] = clean_map
                fetched_out[h_str] = ts
        return (cwds_out, fetched_out)
    except Exception:
        return ({}, {})


def save_remote_ws_cache(
    by_host: dict[str, list[dict[str, Any]]],
    os_by_host: dict[str, str] | None = None,
    fetched_at_by_host: dict[str, float] | None = None,
    *,
    session_cwds_by_host: dict[str, dict[str, str]] | None = None,
    cwds_fetched_at_by_host: dict[str, float] | None = None,
    now: float | None = None,
) -> None:
    """Persist per-host remote workspaces and live session CWDs preserving per-host timestamps."""
    try:
        cur_now = time.time() if now is None else float(now)
        os_map = os_by_host or {}
        ts_map = fetched_at_by_host or {}
        cwds_map = session_cwds_by_host or {}
        cwds_ts_map = cwds_fetched_at_by_host or {}
        all_hosts = set(by_host.keys()) | set(os_map.keys()) | set(cwds_map.keys())
        payload: dict[str, dict[str, Any]] = {}
        for h in all_hosts:
            has_ws = h in by_host or h in os_map
            h_ts = float(ts_map[h]) if h in ts_map else cur_now
            entry: dict[str, Any] = {
                'fetched_at': h_ts,
                'ts': h_ts,
                'workspaces': by_host.get(h, []) if has_ws else None,
                'os_id': os_map.get(h, ''),
            }
            if h in cwds_map and isinstance(cwds_map[h], dict):
                entry['session_cwds'] = dict(cwds_map[h])
                entry['cwds_fetched_at'] = float(cwds_ts_map[h]) if h in cwds_ts_map else cur_now
            payload[h] = entry
        mux_json_store.atomic_write_json(mux_paths.remote_ws_cache_path(), payload, separators=(',', ':'))
    except Exception:
        pass


def _normalize_zmx_cwd(raw: str) -> str:
    s = (raw or '').strip()
    if not s:
        return ''
    if s.startswith('file://'):
        parsed = urllib.parse.urlparse(s)
        s = urllib.parse.unquote(parsed.path or '')
    return mux_remote_ctx.sanitize_cwd(s) or ''


def _parse_session_cwds_output(stdout: str) -> dict[str, str]:
    """Parse ``SESS_CWD <pid> <session> <cwd>`` lines into ``{session: cwd}`` (lowest PID wins)."""
    by_sess: dict[str, tuple[int, str]] = {}
    for raw_line in (stdout or '').splitlines():
        line = raw_line.strip()
        if not line.startswith('SESS_CWD '):
            continue
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        with suppress(ValueError):
            pid = int(parts[1])
            sess = parts[2].strip()
            cwd = _normalize_zmx_cwd(parts[3])
            if sess and cwd:
                prev = by_sess.get(sess)
                if prev is None or pid < prev[0]:
                    by_sess[sess] = (pid, cwd)
    return {sess: cwd for sess, (_pid, cwd) in by_sess.items()}


_REMOTE_CWD_PROBE_CMD = (
    'sh -c \''
    'PATH="$HOME/.local/bin:/usr/local/bin:/opt/homebrew/bin:$PATH"; '
    + mux_remote_ctx.REMOTE_FIX_DETACHED_CWD_SH
    + 'ZMX=$(command -v zmx 2>/dev/null || true); '
    'if [ -n "$ZMX" ]; then '
    '  zout=$("$ZMX" list 2>/dev/null); '
    '  while IFS= read -r line; do '
    '    s=""; p=""; c=""; '
    '    for tok in $line; do '
    '      case "$tok" in name=*|session_name=*) s="${tok#*=}" ;; pid=*) p="${tok#pid=}" ;; cwd=*) c="${tok#cwd=}" ;; esac; '
    '    done; '
    '    [ -n "$s" ] && [ -n "$p" ] || continue; '
    '    d=$(readlink "/proc/$p/cwd" 2>/dev/null || true); '
    '    if [ -n "$d" ]; then _fix_cwd "$d"; d="$_rcwd"; fi; '
    '    [ -z "$d" ] && [ -n "$c" ] && d="$c"; '
    '    [ -n "$d" ] && printf "SESS_CWD %s %s %s\\n" "$p" "$s" "$d"; '
    '  done <<EOF\n$zout\nEOF\n'
    'fi\''
)


def probe_local_session_cwds() -> dict[str, str]:
    """Return live local zmx ``{session: cwd}`` mapping using telemetry's local zmx collector."""
    try:
        from . import telemetry as mux_telemetry
        cwds, *_ = mux_telemetry._collect_local_zmx_sessions()
        if not isinstance(cwds, dict):
            return {}
        out: dict[str, str] = {}
        for sess, raw_cwd in cwds.items():
            s = str(sess or '').strip()
            c = _normalize_zmx_cwd(str(raw_cwd or ''))
            if s and c:
                out[s] = c
        return out
    except Exception:
        return {}


def probe_remote_session_cwds_passive(host: str) -> dict[str, str] | None:
    """Probe live remote zmx session CWDs ONLY if tunnel/ControlMaster is alive (never wakes sleeping hosts)."""
    if not host or shpool_state.is_local_host(host):
        return None
    from . import mux_bridge
    ok_rpc, res_rpc, err_rpc = mux_bridge.rpc_call(
        host,
        'session_cwds',
        {},
        timeout=2.5,
        require_cached_tunnel=True,
    )
    if ok_rpc and isinstance(res_rpc, dict) and isinstance(res_rpc.get('cwds'), dict):
        return {
            str(k): str(v)
            for k, v in res_rpc['cwds'].items()
            if isinstance(k, str) and isinstance(v, str) and k and v.startswith('/')
        }
    if not ok_rpc and err_rpc and err_rpc not in mux_bridge.RPC_FALLBACK_ERRORS:
        return None
    if not shpool_state.is_control_master_alive(host):
        return None
    try:
        argv = mux_ssh_util.ssh_argv(
            host,
            _REMOTE_CWD_PROBE_CMD,
            stdin_null=True,
            disable_tty=True,
            mux_only=True,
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
        if res.returncode != 0:
            return None
        return _parse_session_cwds_output(res.stdout)
    except Exception:
        return None


def probe_all_session_cwds_passive(
    hosts: list[str],
    *,
    include_local: bool = True,
    max_workers: int = MAX_PASSIVE_PROBE_WORKERS,
    timeout: float = 5.0,
) -> dict[str, dict[str, str]]:
    """Concurrently probe live zmx session CWDs for local and open remote hosts."""
    targets: list[str] = []
    if include_local:
        targets.append(shpool_mux.LOCAL_HOST_ALIAS)
    for h in dict.fromkeys(hosts):
        if h and not shpool_state.is_local_host(h):
            targets.append(h)
    if not targets:
        return {}
    workers = max(1, min(int(max_workers), len(targets)))
    results: dict[str, dict[str, str]] = {}
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix='kmux-cwd-probe')
    try:
        fut_to_host = {
            pool.submit(
                probe_local_session_cwds if h == shpool_mux.LOCAL_HOST_ALIAS else probe_remote_session_cwds_passive,
                *(() if h == shpool_mux.LOCAL_HOST_ALIAS else (h,)),
            ): h
            for h in targets
        }
        done, _not_done = cf_wait(list(fut_to_host.keys()), timeout=timeout)
        for fut in done:
            h = fut_to_host[fut]
            with suppress(Exception):
                val = fut.result()
                if isinstance(val, dict):
                    results[h] = val
    finally:
        pool.shutdown(wait=False)
    return results


def list_remote_workspaces_passive(host: str) -> tuple[list[dict[str, Any]] | None, str]:
    """List remote workspaces ONLY if mux tunnel or ControlMaster is already alive (never wakes sleeping hosts)."""
    if not host or shpool_state.is_local_host(host):
        return (None, '')
    if not shpool_state.is_host_connected(host):
        return (None, '')
    ok, data, _err = shpool_mux._run_remote_mux(
        host,
        ['list'],
        timeout=2.5,
        batch_mode=True,
        allow_wake=False,
    )
    if not ok:
        return (None, '')
    rows = data.get('workspaces')
    os_id = (data.get('os_id') or '').strip().lower()
    return (rows if isinstance(rows, list) else None, os_id)


def probe_remote_hosts_passive(
    hosts: list[str],
    *,
    max_workers: int = MAX_PASSIVE_PROBE_WORKERS,
    timeout: float = 5.0,
) -> dict[str, tuple[list[dict[str, Any]] | None, str]]:
    """Probe remote hosts passively using a bounded thread pool (P1-6)."""
    unique = [h for h in dict.fromkeys(hosts) if h and not shpool_state.is_local_host(h)]
    if not unique:
        return {}
    workers = max(1, min(int(max_workers), len(unique)))
    results: dict[str, tuple[list[dict[str, Any]] | None, str]] = {}
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix='kmux-probe')
    try:
        fut_to_host = {pool.submit(list_remote_workspaces_passive, h): h for h in unique}
        done, _not_done = cf_wait(list(fut_to_host.keys()), timeout=timeout)
        for fut in done:
            h = fut_to_host[fut]
            with suppress(Exception):
                results[h] = fut.result()
    finally:
        pool.shutdown(wait=False)
    return results


# --- Selection preservation helpers (P1-6) ---

def selection_key_for_item(item: dict[str, Any] | None) -> tuple[Any, ...] | None:
    if not isinstance(item, dict):
        return None
    kind = item.get('kind')
    if kind == 'session':
        skey = item.get('session_key')
        if skey:
            return ('session', skey)
        return ('session', item.get('host'), item.get('ws_id'), item.get('os_wid'))
    if kind == 'tab':
        tid = item.get('tab_id')
        return ('tab', item.get('parent_key'), tid if tid is not None else item.get('tab_idx'))
    if kind == 'host_header':
        return ('host_header', item.get('host'))
    if kind == 'window_header':
        return ('window_header', item.get('os_wid'))
    return None


def _ui_state_path() -> str:
    env_p = (os.environ.get('KMUX_UI_STATE_FILE') or '').strip()
    if env_p:
        return os.path.expanduser(env_p)
    return os.path.join(mux_paths.state_dir(), 'kmux-ui-state.json')


def load_ui_state() -> dict[str, Any]:
    """Load persisted kmux popup UI view state (`expanded_sessions`, `group_by`)."""
    p = _ui_state_path()
    if not os.path.exists(p):
        return {'expanded_sessions': [], 'group_by': 'host'}
    try:
        with open(p, encoding='utf-8') as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return {'expanded_sessions': [], 'group_by': 'host'}
        exp_raw = raw.get('expanded_sessions')
        exp = [str(k) for k in exp_raw if isinstance(k, str) and k][:256] if isinstance(exp_raw, list) else []
        gb = str(raw.get('group_by') or 'host').strip()
        if gb not in ('host', 'window'):
            gb = 'host'
        return {'expanded_sessions': exp, 'group_by': gb}
    except Exception:
        return {'expanded_sessions': [], 'group_by': 'host'}


def save_ui_state(expanded_sessions: set[str] | list[str], group_by: str = 'host') -> None:
    """Atomically persist kmux popup UI view state (`expanded_sessions`, `group_by`)."""
    gb = group_by if group_by in ('host', 'window') else 'host'
    exp = sorted({str(k) for k in expanded_sessions if isinstance(k, str) and k})[:256]
    with suppress(OSError, ValueError):
        mux_json_store.atomic_write_json(_ui_state_path(), {
            'expanded_sessions': exp,
            'group_by': gb,
        })


def clear_ui_state() -> None:
    """Remove persisted kmux popup UI state file (mainly for tests)."""
    with suppress(OSError):
        p = _ui_state_path()
        if os.path.exists(p):
            os.unlink(p)


def build_tabs_from_host_groups(host_groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build `tabs` search view items directly from live `host_groups` (0ms in-memory switch)."""
    raw_entries: list[tuple[tuple[int, int, int, int], dict[str, Any]]] = []
    order_idx = 0
    for grp in host_groups:
        host = str(grp.get('host') or 'local')
        host_disp = 'local' if host == 'local' else mux_config.display_host_alias(host)
        for sess in grp.get('sessions') or []:
            if not sess.get('attached_here'):
                continue
            ow_id = int(sess.get('os_wid') or 0)
            win_num = int(sess.get('win_num') or 1)
            in_cur = bool(sess.get('in_current_win'))
            sess_focused = bool(sess.get('is_focused'))
            ws_name = str(sess.get('ws_name') or '')
            sname = str(sess.get('session_name') or '__local__')
            color = str(sess.get('color') or 'teal')
            for tab in sess.get('tabs') or []:
                order_idx += 1
                t_active = bool(tab.get('is_active'))
                statuses = list(tab.get('agent_statuses') or [])
                label = str(tab.get('title') or '').strip()
                raw_t = str(tab.get('raw_title') or label).strip()
                entry = {
                    'seq': order_idx,
                    'os_wid': ow_id,
                    'win_num': win_num,
                    'in_current_win': in_cur,
                    'tab_id': tab.get('tab_id'),
                    'session_name': sname,
                    'host': host,
                    'host_disp': host_disp,
                    'ws_name': ws_name,
                    'color': color,
                    'pin_icon': str(tab.get('pin_icon') or ''),
                    'pin_badge': str(tab.get('pin_badge') or ''),
                    'tab_badge': str(tab.get('tab_badge') or ''),
                    'label': label,
                    'title': raw_t,
                    'is_active': t_active,
                    'agent_icons': str(tab.get('agent_icons') or ''),
                    'agent_statuses': statuses,
                    'agent_status': str(statuses[0]) if statuses else '',
                    'has_bell': bool(tab.get('has_bell')),
                    'has_alert': bool(tab.get('has_alert')),
                    'notify_suppress': bool(tab.get('notify_suppress')),
                    'notify_always': bool(tab.get('notify_always')),
                    'notify_priority': str(tab.get('notify_priority') or ''),
                    'is_zoomed': bool(tab.get('is_zoomed')),
                }
                sort_key = (0 if in_cur else 1, 0 if sess_focused else 1, win_num, order_idx)
                raw_entries.append((sort_key, entry))
    raw_entries.sort(key=lambda pair: pair[0])
    out: list[dict[str, Any]] = []
    for seq, (_, entry) in enumerate(raw_entries, start=1):
        entry['seq'] = seq
        out.append(entry)
    return out


def find_active_session_idx(flat: list[dict[str, Any]]) -> int:
    """Return index of the focused active session (fallback: any active session, then first session)."""
    for idx, it in enumerate(flat):
        if it.get('kind') == 'session' and it.get('is_focused'):
            return idx
    for idx, it in enumerate(flat):
        if it.get('kind') == 'session' and it.get('is_active'):
            return idx
    for idx, it in enumerate(flat):
        if it.get('kind') == 'session':
            return idx
    return 0


def find_active_tab_idx(
    flat: list[dict[str, Any]],
    *,
    preferred_session_key: str = '',
) -> int | None:
    """Return index of the active tab row in `flat` (preferring `preferred_session_key`, else focused session)."""
    if preferred_session_key:
        for idx, it in enumerate(flat):
            if it.get('kind') == 'tab' and it.get('parent_key') == preferred_session_key and it.get('is_active'):
                return idx
        return None
    focused_keys = {
        str(it.get('session_key') or '')
        for it in flat
        if it.get('kind') == 'session' and it.get('is_focused') and it.get('session_key')
    }
    if focused_keys:
        for idx, it in enumerate(flat):
            if it.get('kind') == 'tab' and it.get('parent_key') in focused_keys and it.get('is_active'):
                return idx
    for idx, it in enumerate(flat):
        if it.get('kind') == 'tab' and it.get('is_active'):
            return idx
    return None


def restore_selection_idx(
    flat: list[dict[str, Any]],
    prev_key: tuple[Any, ...] | None,
    fallback_idx: int,
) -> int:
    if not flat:
        return 0
    if prev_key is not None:
        for idx, item in enumerate(flat):
            if selection_key_for_item(item) == prev_key:
                return idx
        # If a previously selected tab collapsed/closed, land on its parent session if still present
        if prev_key[0] == 'tab' and len(prev_key) >= 2 and prev_key[1]:
            parent_key = ('session', prev_key[1])
            for idx, item in enumerate(flat):
                if selection_key_for_item(item) == parent_key:
                    return idx
    return max(0, min(fallback_idx, len(flat) - 1))


# --- Host tree builder ---

def _resolve_snapshot_pid(parent_kitty_pid: int, listen_on: str, target_to: str) -> int | None:
    if parent_kitty_pid > 1:
        return parent_kitty_pid
    if listen_on:
        m_kpid = re.search(r'kitty-(\d+)$', listen_on)
        if m_kpid:
            return int(m_kpid.group(1))
    if not target_to:
        kpid_env = os.environ.get('KITTY_PID', '').strip()
        if kpid_env.isdigit():
            return int(kpid_env)
    return None


def _is_ls_aux_window(w: dict[str, Any], reg_panes: dict[str, dict[str, Any]]) -> bool:
    uv = w.get('user_vars') or {}
    if uv.get('kmux_aux_pane') == '1':
        return True
    w_id_key = str(w.get('id')) if w.get('id') is not None else ''
    if w_id_key:
        reg = reg_panes.get(w_id_key)
        if isinstance(reg, dict) and reg.get('aux'):
            return True
    return False


def _ls_window_has_managed_session(w: dict[str, Any], reg_panes: dict[str, dict[str, Any]]) -> bool:
    uv = w.get('user_vars') or {}
    if uv.get('shpool_session'):
        return True
    w_id_key = str(w.get('id')) if w.get('id') is not None else ''
    if w_id_key:
        reg = reg_panes.get(w_id_key)
        if isinstance(reg, dict) and reg.get('session'):
            return True
    return False


def _primary_ls_tab_window(
    t_wins: list[dict[str, Any]],
    reg_panes: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Return the anchored primary pane for a `kitten @ ls` tab via `tab_model.select_primary_window`."""
    live_ws = [w for w in t_wins if isinstance(w, dict)]
    if not live_ws:
        return None
    aw = next((w for w in live_ws if w.get('is_active')), live_ws[0])
    return tab_model.select_primary_window(
        live_ws,
        aw,
        is_aux_fn=lambda w: _is_ls_aux_window(w, reg_panes),
        is_managed_fn=lambda w: _ls_window_has_managed_session(w, reg_panes),
    )


def _ls_window_local_cwd(w: dict[str, Any] | None) -> str:
    if not isinstance(w, dict):
        return ''
    fg = w.get('foreground_processes') or []
    if isinstance(fg, list):
        for proc in fg:
            if isinstance(proc, dict):
                pcwd = (proc.get('cwd') or '').strip()
                if pcwd:
                    return pcwd
    return (w.get('cwd') or '').strip()


def _ls_window_remote_context(
    w: dict[str, Any] | None,
    reg_panes: dict[str, dict[str, Any]],
) -> dict[str, str]:
    if not isinstance(w, dict):
        return {'host': '', 'session': '', 'cwd': '', 'ws_id': ''}
    w_id_key = str(w.get('id')) if w.get('id') is not None else ''
    reg_ident = reg_panes.get(w_id_key) if w_id_key else None
    if isinstance(reg_ident, dict):
        ident = reg_ident
    else:
        ident = mux_remote_ctx.extract_identity_from_cmdline(w.get('cmdline') or []) or {}
    host = (ident.get('host') or ident.get('ctl_host') or '').strip()
    sess = (ident.get('session') or '').strip()
    ws_id = (ident.get('ws_id') or '').strip()
    if ws_id and mux_manifest.WS_ID_RE.fullmatch(ws_id) is None:
        ws_id = ''
    if host and not mux_ssh_util.is_local_host(host) and not mux_ssh_util.is_valid_host(host):
        host = ''
    if not host:
        fg = w.get('foreground_processes') or []
        if isinstance(fg, list):
            for proc in fg:
                if not isinstance(proc, dict):
                    continue
                cl = proc.get('cmdline')
                if cl:
                    fg_h, fg_s = mux_remote_ctx.extract_host_from_cmdline(list(cl))
                    if fg_h:
                        host = fg_h
                        if not sess and fg_s:
                            sess = fg_s
                        break
    if host and mux_ssh_util.is_local_host(host):
        host = shpool_mux.LOCAL_HOST_ALIAS
    uv = w.get('user_vars') or {}
    if not sess:
        cand_sess = (uv.get('shpool_session') or '').strip()
        if cand_sess and not mux_manifest.has_control_chars(cand_sess):
            sess = cand_sess
    cwd = mux_remote_ctx.sanitize_cwd(uv.get('remote_cwd')) or ''
    return {'host': host, 'session': sess, 'cwd': cwd, 'ws_id': ws_id}


def resolve_ls_tab_summary(
    t: dict[str, Any],
    reg_panes: dict[str, dict[str, Any]],
    *,
    fallback_idx: int = 0,
    session_cwds_by_host: dict[str, dict[str, str]] | None = None,
    manifest_tab_cwd: str = '',
) -> dict[str, Any]:
    """Resolve tab-bar-matching label and live alert/agent/mute/pin/badge indicators from `kitten @ ls`."""
    t_wins = [w for w in (t.get('windows') or []) if isinstance(w, dict)]
    active_win = next((w for w in t_wins if w.get('is_active')), None)
    raw_tab_title = (t.get('title') or '').strip()
    explicit_name = (t.get('name') or '').strip() or (raw_tab_title if t.get('title_overridden') else '')

    def _resolve_cwd(_w: Any, ctx: dict[str, Any]) -> str:
        h = (ctx.get('host') or '').strip()
        s = (ctx.get('session') or '').strip()
        if h and s and isinstance(session_cwds_by_host, dict):
            host_cwds = session_cwds_by_host.get(h)
            if isinstance(host_cwds, dict):
                live_c = mux_remote_ctx.sanitize_cwd(host_cwds.get(s))
                if live_c:
                    return live_c
        if manifest_tab_cwd:
            m_c = mux_remote_ctx.sanitize_cwd(manifest_tab_cwd)
            if m_c:
                return m_c
        return (ctx.get('cwd') or '').strip()

    summary = tab_model.summarize_tab(
        t_wins,
        active_window=active_win,
        explicit_name=explicit_name,
        raw_tab_title=raw_tab_title,
        layout_name=str(t.get('layout') or ''),
        num_windows=len(t_wins),
        is_aux_fn=lambda w: _is_ls_aux_window(w, reg_panes),
        is_managed_fn=lambda w: _ls_window_has_managed_session(w, reg_panes),
        context_fn=lambda w: _ls_window_remote_context(w, reg_panes),
        resolve_cwd_fn=_resolve_cwd,
        local_cwd_fn=_ls_window_local_cwd,
        is_local_host_fn=shpool_state.is_local_host,
        fallback_label=f'tab {fallback_idx + 1}',
    )
    return {
        'label': summary['label'],
        'raw_title': raw_tab_title,
        'cwd': summary['cwd'],
        'pin_icon': summary['pin_icon'],
        'pin_badge': summary['pin_badge'],
        'tab_badge': summary['tab_badge'],
        'agent_icons': summary['agent_icons'],
        'agent_statuses': summary['agent_statuses'],
        'has_bell': summary['has_bell'],
        'has_alert': summary['has_alert'],
        'notify_suppress': summary['notify_suppress'],
        'notify_always': summary['notify_always'],
        'notify_priority': summary['notify_priority'],
        'is_zoomed': summary['is_zoomed'],
    }


def _finalize_session_indicators(sess: dict[str, Any]) -> None:
    tabs = sess.get('tabs') or []
    running = done = needs_input = error = 0
    vcs_unresolved = vcs_submit = 0
    other_tab_badges: list[str] = []
    urgent_pins: list[tuple[str, str]] = []
    regular_pins: list[list[str]] = []  # [icon, badge]
    pin_num_idx: dict[str, int] = {}
    has_bell = False
    has_alert = False
    muted_tabs = 0
    alert_tabs = 0
    for tab in tabs:
        is_muted = bool(tab.get('notify_suppress'))
        is_none = (tab.get('notify_priority') or '').strip().lower() == 'none' and not bool(tab.get('notify_always'))
        if is_muted:
            muted_tabs += 1
        if tab.get('has_alert'):
            has_alert = True
            alert_tabs += 1
        if tab.get('has_bell'):
            has_bell = True
        if is_muted or is_none:
            continue
        for st in (tab.get('agent_statuses') or ()):
            if st == 'running':
                running += 1
            elif st == 'done':
                done += 1
            elif st == 'needs_input':
                needs_input += 1
            elif st == 'error':
                error += 1
        tb = (tab.get('tab_badge') or '').strip()
        if tb:
            u_cnt, s_cnt = tab_model.parse_vcs_badge_counts(tb)
            vcs_unresolved += u_cnt
            vcs_submit += s_cnt
            rem_tb = tab_model.strip_vcs_badges(tb)
            if rem_tb:
                for tok in rem_tb.split():
                    if tok not in other_tab_badges and len(other_tab_badges) < 2:
                        other_tab_badges.append(tok)
        p_icon = (tab.get('pin_icon') or '').strip()
        p_badge = (tab.get('pin_badge') or '').strip()
        if p_icon and p_badge:
            if p_badge in ('0m', 'now'):
                pair = (p_icon, p_badge)
                if pair not in urgent_pins:
                    urgent_pins.append(pair)
            elif tab_model.BADGE_NUM_RE.match(p_badge):
                if p_icon in pin_num_idx:
                    idx = pin_num_idx[p_icon]
                    regular_pins[idx][1] = str(int(regular_pins[idx][1]) + int(p_badge))
                else:
                    pin_num_idx[p_icon] = len(regular_pins)
                    regular_pins.append([p_icon, p_badge])
            else:
                pair_list = [p_icon, p_badge]
                if pair_list not in regular_pins:
                    regular_pins.append(pair_list)
    sess['agent_counts'] = {
        'running': running,
        'done': done,
        'needs_input': needs_input,
        'error': error,
    }
    sess['vcs_counts'] = {
        'unresolved': vcs_unresolved,
        'submit': vcs_submit,
    }
    sess['other_tab_badges'] = other_tab_badges
    sess['pin_badges'] = urgent_pins + [(ic, bd) for ic, bd in regular_pins]
    sess['has_alert'] = has_alert
    sess['has_bell'] = has_bell
    sess['alert_tabs'] = alert_tabs
    sess['all_muted'] = bool(tabs) and (muted_tabs == len(tabs))
    sess['muted_tabs'] = muted_tabs


def _build_unattached_session(host: str, ws: dict[str, Any]) -> dict[str, Any]:
    wid = str(ws.get('id') or '').strip()
    wname = (ws.get('name') or wid).strip()
    sname = shpool_state.make_kitty_session_name(host, wid)
    att_panes = int(ws.get('attached_panes') or 0)
    owner_host = (ws.get('owner_host') or '').strip() if att_panes > 0 else ''
    raw_tabs = ws.get('tabs') or []
    skey = f'avail:{host}:{wid}'
    tab_rows: list[dict[str, Any]] = []
    first_cwd = ''
    for idx, rt in enumerate(raw_tabs):
        rcwd = (rt.get('cwd') or '').strip()
        scwd = short_cwd(rcwd)
        if scwd and not first_cwd:
            first_cwd = scwd
        raw_t = (rt.get('title') or '').strip()
        rtitle = raw_t or workspace_or_dir(rcwd) or scwd or f'tab {idx + 1}'
        tab_rows.append({
            'kind': 'tab',
            'parent_key': skey,
            'attached_here': False,
            'is_shpool': True,
            'os_wid': None,
            'host': host,
            'ws_id': wid,
            'ws_name': wname,
            'session_name': sname,
            'tab_id': None,
            'tab_idx': int(rt.get('idx', idx)),
            'title': rtitle,
            'raw_title': raw_t,
            'cwd': scwd,
            'panes_count': int(rt.get('panes_count') or 1),
            'is_active': False,
            'pin_icon': '',
            'pin_badge': '',
            'tab_badge': '',
            'agent_icons': '',
            'agent_statuses': [],
            'has_bell': False,
            'has_alert': False,
            'notify_suppress': False,
            'notify_always': False,
            'notify_priority': '',
            'is_zoomed': False,
        })
    sess_dict = {
        'kind': 'session',
        'session_key': skey,
        'os_wid': None,
        'win_num': 0,
        'attached_here': False,
        'is_shpool': True,
        'host': host,
        'ws_id': wid,
        'ws_name': wname,
        'session_name': sname,
        'color': shpool_state.get_or_assign_session_color(sname),
        'tab_id': None,
        'tabs_count': int(ws.get('tabs_count') or len(tab_rows)),
        'panes_count': int(ws.get('panes_count') or 0),
        'is_active': False,
        'is_focused': False,
        'detached': not bool(owner_host),
        'owner_host': owner_host,
        'summary': first_cwd,
        'tabs': tab_rows,
    }
    _finalize_session_indicators(sess_dict)
    return sess_dict


def _collect_kitty_os_windows(
    os_windows: list[Any],
    *,
    current_os_wid: int | None,
    reg_panes: dict[str, dict[str, Any]],
    reg_ws_by_key: dict[tuple[str, str], dict[str, Any]],
    snapshot_verified: bool,
    host_os: dict[str, str],
    session_cwds_by_host: dict[str, dict[str, str]] | None = None,
    manifest_tabs_by_ws: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], set[tuple[str, str]], set[str]]:
    by_host: dict[str, list[dict[str, Any]]] = {}
    open_ws_keys: set[tuple[str, str]] = set()
    focused_hosts: set[str] = set()
    win_num = 0
    manifest_map = manifest_tabs_by_ws or {}

    any_os_focused = any(isinstance(o, dict) and bool(o.get('is_focused')) for o in os_windows)

    for ow in os_windows:
        if not isinstance(ow, dict):
            continue
        ow_id = ow.get('id')
        if not isinstance(ow_id, int):
            continue
        tabs = ow.get('tabs') or []
        if not tabs:
            continue
        win_num += 1
        if current_os_wid is not None:
            is_current = (ow_id == current_os_wid)
        elif any_os_focused:
            is_current = bool(ow.get('is_focused'))
        else:
            is_current = bool(ow.get('is_active'))

        shpool_buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
        shpool_meta: dict[tuple[str, str], dict[str, Any]] = {}
        local_bucket: list[dict[str, Any]] = []

        for t in tabs:
            t_id = t.get('id')
            t_active = bool(t.get('is_active'))
            t_wins = t.get('windows') or []
            p_count = len(t_wins)
            found_host = ''
            found_ws_id = ''
            found_ws_name = ''
            found_cwd = ''
            is_placeholder = False
            for w in t_wins:
                uv = w.get('user_vars') or {}
                w_id_key = str(w.get('id')) if w.get('id') is not None else ''
                reg_ident = reg_panes.get(w_id_key) if w_id_key else None
                if isinstance(reg_ident, dict):
                    ident = reg_ident
                else:
                    ident = mux_remote_ctx.extract_identity_from_cmdline(w.get('cmdline') or []) or {}
                h = (ident.get('host') or ident.get('ctl_host') or '').strip()
                wid = (ident.get('ws_id') or '').strip()
                wname = (ident.get('ws_name') or '').strip()
                if wid and not wname:
                    ws_rec = reg_ws_by_key.get((h, wid))
                    if ws_rec and ws_rec.get('ws_name'):
                        wname = str(ws_rec['ws_name']).strip()
                if not wname and wid:
                    cand_wname = (uv.get('shpool_ws_name') or '').strip()
                    if cand_wname and not mux_manifest.has_control_chars(cand_wname):
                        wname = cand_wname
                if wid and mux_manifest.WS_ID_RE.fullmatch(wid) is None:
                    wid = ''
                if h and not mux_ssh_util.is_local_host(h) and not mux_ssh_util.is_valid_host(h):
                    h = ''
                rcwd = (uv.get('remote_cwd') or '').strip()
                if h and wid:
                    found_host = found_host or h
                    found_ws_id = found_ws_id or wid
                    found_ws_name = found_ws_name or wname or wid
                if rcwd and not found_cwd:
                    found_cwd = rcwd
                if ident.get('is_placeholder'):
                    is_placeholder = True

            if found_host and found_ws_id:
                key = (found_host, found_ws_id)
                open_ws_keys.add(key)
                if key not in shpool_meta:
                    shpool_meta[key] = {
                        'host': found_host,
                        'ws_id': found_ws_id,
                        'ws_name': found_ws_name or found_ws_id,
                        'tab_id': t_id,
                        'is_placeholder': is_placeholder,
                    }
                shpool_buckets.setdefault(key, []).append({
                    't': t,
                    't_id': t_id,
                    't_active': t_active,
                    'p_count': p_count,
                    'found_cwd': found_cwd,
                    'is_placeholder': is_placeholder,
                })
            else:
                local_bucket.append({
                    't': t,
                    't_id': t_id,
                    't_active': t_active,
                    'p_count': p_count,
                })

        for key, bucket in shpool_buckets.items():
            meta = shpool_meta[key]
            found_host = meta['host']
            found_ws_id = meta['ws_id']
            sname = shpool_state.make_kitty_session_name(found_host, found_ws_id)
            grp: dict[str, Any] = {
                'kind': 'session',
                'session_key': f'open:{ow_id}:{sname}',
                'os_wid': ow_id,
                'win_num': win_num,
                'in_current_win': is_current,
                'attached_here': True,
                'snapshot_verified': snapshot_verified,
                'is_shpool': True,
                'host': found_host,
                'ws_id': found_ws_id,
                'ws_name': meta['ws_name'],
                'session_name': sname,
                'color': shpool_state.get_or_assign_session_color(sname),
                'tab_id': meta['tab_id'],
                'tabs_count': 0,
                'panes_count': 0,
                'is_active': False,
                'is_focused': False,
                'detached': meta['is_placeholder'],
                'owner_host': '',
                'summary': '',
                'tabs': [],
            }
            saved_tabs = manifest_map.get(key) or []
            use_manifest_cwds = len(saved_tabs) == len(bucket)
            for tab_idx_in_sess, item in enumerate(bucket):
                t = item['t']
                t_id = item['t_id']
                t_active = item['t_active']
                p_count = item['p_count']
                found_cwd = item['found_cwd']
                m_cwd = ''
                if use_manifest_cwds and isinstance(saved_tabs[tab_idx_in_sess], dict):
                    m_cwd = str(saved_tabs[tab_idx_in_sess].get('cwd') or '').strip()
                tab_info = resolve_ls_tab_summary(
                    t,
                    reg_panes,
                    fallback_idx=tab_idx_in_sess,
                    session_cwds_by_host=session_cwds_by_host,
                    manifest_tab_cwd=m_cwd,
                )
                eff_cwd = tab_info['cwd'] or found_cwd
                grp['tabs'].append({
                    'kind': 'tab',
                    'parent_key': grp['session_key'],
                    'attached_here': True,
                    'snapshot_verified': snapshot_verified,
                    'is_shpool': True,
                    'os_wid': ow_id,
                    'host': found_host,
                    'ws_id': found_ws_id,
                    'ws_name': grp['ws_name'],
                    'session_name': grp['session_name'],
                    'tab_id': t_id,
                    'tab_idx': tab_idx_in_sess,
                    'title': tab_info['label'],
                    'raw_title': tab_info['raw_title'],
                    'cwd': short_cwd(eff_cwd),
                    'panes_count': p_count,
                    'is_active': t_active,
                    'pin_icon': tab_info['pin_icon'],
                    'pin_badge': tab_info['pin_badge'],
                    'tab_badge': tab_info['tab_badge'],
                    'agent_icons': tab_info['agent_icons'],
                    'agent_statuses': tab_info['agent_statuses'],
                    'has_bell': tab_info['has_bell'],
                    'has_alert': tab_info['has_alert'],
                    'notify_suppress': tab_info['notify_suppress'],
                    'notify_always': tab_info['notify_always'],
                    'notify_priority': tab_info['notify_priority'],
                    'is_zoomed': tab_info['is_zoomed'],
                })
                grp['tabs_count'] += 1
                grp['panes_count'] += p_count
                if item['is_placeholder']:
                    grp['detached'] = True
                if t_active:
                    grp['is_active'] = True
                    grp['is_focused'] = is_current
                    grp['tab_id'] = t_id
                    if is_current:
                        focused_hosts.add(found_host)
                if eff_cwd and (t_active or not grp['summary']):
                    grp['summary'] = short_cwd(eff_cwd)
                elif tab_info['label'] and not grp['summary']:
                    grp['summary'] = tab_info['label']
            _finalize_session_indicators(grp)
            by_host.setdefault(grp['host'], []).append(grp)

        if local_bucket:
            local_group: dict[str, Any] = {
                'kind': 'session',
                'session_key': f'open:{ow_id}:__local__',
                'os_wid': ow_id,
                'win_num': win_num,
                'in_current_win': is_current,
                'attached_here': True,
                'snapshot_verified': snapshot_verified,
                'is_shpool': False,
                'host': 'local',
                'ws_id': '',
                'ws_name': 'unmanaged',
                'session_name': '__local__',
                'color': 'teal',
                'tab_id': local_bucket[0]['t_id'],
                'tabs_count': 0,
                'panes_count': 0,
                'is_active': False,
                'is_focused': False,
                'detached': False,
                'owner_host': '',
                'titles': [],
                'summary': '',
                'tabs': [],
            }
            for tab_idx_in_sess, item in enumerate(local_bucket):
                t = item['t']
                t_id = item['t_id']
                t_active = item['t_active']
                p_count = item['p_count']
                tab_info = resolve_ls_tab_summary(
                    t,
                    reg_panes,
                    fallback_idx=tab_idx_in_sess,
                    session_cwds_by_host=session_cwds_by_host,
                )
                local_group['tabs'].append({
                    'kind': 'tab',
                    'parent_key': local_group['session_key'],
                    'attached_here': True,
                    'snapshot_verified': snapshot_verified,
                    'is_shpool': False,
                    'os_wid': ow_id,
                    'host': 'local',
                    'ws_id': '',
                    'ws_name': 'unmanaged',
                    'session_name': '__local__',
                    'tab_id': t_id,
                    'tab_idx': tab_idx_in_sess,
                    'title': tab_info['label'],
                    'raw_title': tab_info['raw_title'],
                    'cwd': short_cwd(tab_info['cwd']),
                    'panes_count': p_count,
                    'is_active': t_active,
                    'pin_icon': tab_info['pin_icon'],
                    'pin_badge': tab_info['pin_badge'],
                    'tab_badge': tab_info['tab_badge'],
                    'agent_icons': tab_info['agent_icons'],
                    'agent_statuses': tab_info['agent_statuses'],
                    'has_bell': tab_info['has_bell'],
                    'has_alert': tab_info['has_alert'],
                    'notify_suppress': tab_info['notify_suppress'],
                    'notify_always': tab_info['notify_always'],
                    'notify_priority': tab_info['notify_priority'],
                    'is_zoomed': tab_info['is_zoomed'],
                })
                local_group['tabs_count'] += 1
                local_group['panes_count'] += p_count
                if t_active:
                    local_group['is_active'] = True
                    local_group['is_focused'] = is_current
                    local_group['tab_id'] = t_id
                    if is_current:
                        focused_hosts.add('local')
                if tab_info['label'] and tab_info['label'] not in local_group['titles']:
                    local_group['titles'].append(tab_info['label'])
            _finalize_session_indicators(local_group)
            local_group['summary'] = ', '.join(local_group['titles'][:2])
            by_host.setdefault('local', []).append(local_group)

    return (by_host, open_ws_keys, focused_hosts)


def query_host_tree(
    current_os_wid: int | None = None,
    remote_ws_by_host: dict[str, list[dict[str, Any]]] | None = None,
    remote_os_by_host: dict[str, str] | None = None,
    *,
    session_cwds_by_host: dict[str, dict[str, str]] | None = None,
    registry_file: str = '',
    registry_token: str = '',
    parent_kitty_pid: int = 0,
    kitty_to: str = '',
    kitten_bin: str = '',
) -> tuple[list[dict[str, Any]], str | None, str | None]:
    """Build Group-by-Host tree combining live Kitty windows, local zmx workspaces, and cached/remote workspaces."""
    target_to = kitty_to or os.environ.get('KMUX_KITTY_TO') or os.environ.get('SP_KITTY_TO', '')
    cmd = [kitten_bin or panel_proto.find_kitten(), '@']
    if target_to:
        cmd.extend(['--to', target_to])
    cmd.append('ls')
    pass_fds: tuple[int, ...] = ()
    listen_on = target_to or os.environ.get('KITTY_LISTEN_ON', '')
    if listen_on.startswith('fd:'):
        with suppress(ValueError):
            pass_fds = (int(listen_on.split(':', 1)[1]),)
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=2.0, pass_fds=pass_fds)
    except Exception as exc:
        return ([], str(exc), None)
    if res.returncode != 0:
        err = (res.stderr or res.stdout or '').strip() or f'kitten @ ls exited {res.returncode}'
        return ([], err.splitlines()[0], None)
    try:
        os_windows = json.loads(res.stdout)
    except Exception as exc:
        return ([], f'parse ls failed: {exc}', None)

    reg_panes: dict[str, dict[str, Any]] = {}
    reg_ws_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    snap_pid = _resolve_snapshot_pid(parent_kitty_pid, listen_on, target_to)
    snap = mux_registry.read_registry_snapshot(
        kitty_pid=snap_pid,
        path=(registry_file or None),
        expected_token=(registry_token or None),
    )
    snapshot_verified = isinstance(snap, dict)
    snapshot_warning: str | None = None
    if snapshot_verified:
        if isinstance(snap.get('panes'), dict):
            reg_panes = snap['panes']
        for wsr in (snap.get('workspaces') or []):
            if isinstance(wsr, dict) and wsr.get('host') and wsr.get('ws_id'):
                reg_ws_by_key[(str(wsr['host']), str(wsr['ws_id']))] = wsr
    else:
        snapshot_warning = 'Registry snapshot unavailable/stale — attached actions gated (press r)'

    local_rows, local_err = shpool_mux.list_workspaces('local')

    eff_session_cwds = session_cwds_by_host
    if eff_session_cwds is None:
        eff_session_cwds, _ = load_session_cwds_cache()

    manifest_tabs_by_ws: dict[tuple[str, str], list[dict[str, Any]]] = load_cached_manifest_tabs()
    if local_err is None:
        for ws in local_rows:
            wid = str(ws.get('id') or '').strip()
            if wid and isinstance(ws.get('tabs'), list):
                manifest_tabs_by_ws[('local', wid)] = ws['tabs']
    if remote_ws_by_host:
        for rhost, rrows in remote_ws_by_host.items():
            for ws in (rrows or ()):
                if isinstance(ws, dict):
                    wid = str(ws.get('id') or '').strip()
                    if wid and isinstance(ws.get('tabs'), list):
                        manifest_tabs_by_ws[(rhost, wid)] = ws['tabs']

    host_os: dict[str, str] = dict(remote_os_by_host or {})
    by_host, open_ws_keys, focused_hosts = _collect_kitty_os_windows(
        os_windows if isinstance(os_windows, list) else [],
        current_os_wid=current_os_wid,
        reg_panes=reg_panes,
        reg_ws_by_key=reg_ws_by_key,
        snapshot_verified=snapshot_verified,
        host_os=host_os,
        session_cwds_by_host=eff_session_cwds,
        manifest_tabs_by_ws=manifest_tabs_by_ws,
    )

    def _add_unattached(host: str, ws: dict[str, Any]) -> None:
        wid = str(ws.get('id') or '').strip()
        if not wid or (host, wid) in open_ws_keys:
            return
        by_host.setdefault(host, []).append(_build_unattached_session(host, ws))

    if local_err is None:
        for ws in local_rows:
            _add_unattached('local', ws)

    if remote_ws_by_host:
        for rhost, rrows in remote_ws_by_host.items():
            for ws in rrows:
                _add_unattached(rhost, ws)

    def _host_sort_key(h: str) -> tuple[int, str]:
        if h == 'local':
            return (0, h)
        sess_list = by_host[h]
        has_open = any(s.get('attached_here') for s in sess_list)
        if h in focused_hosts:
            return (1, h)
        if has_open:
            return (2, h)
        return (3, h)

    groups: list[dict[str, Any]] = []
    for h in sorted(by_host.keys(), key=_host_sort_key):
        s_list = sorted(
            by_host[h],
            key=lambda s: (
                0 if (s.get('attached_here') and s.get('is_shpool') and s.get('is_focused')) else
                1 if (s.get('attached_here') and s.get('is_shpool')) else
                2 if (not s.get('attached_here') and s.get('is_shpool')) else
                3,
                (s.get('ws_name') or '').lower(),
            ),
        )
        groups.append({
            'host': h,
            'os_icon': os_icon_for_host(h, host_os.get(h, '')),
            'sessions': s_list,
        })
    return (groups, None, snapshot_warning)


def find_workspace(workspaces: list[dict[str, Any]], query: str) -> dict[str, Any] | None:
    q = query.strip()
    for ws in workspaces:
        if ws.get('id') == q or ws.get('name') == q:
            return ws
    low = q.lower()
    for ws in workspaces:
        if (ws.get('name') or '').lower() == low:
            return ws
    return None


# --- TUI State model ---

class TuiState:
    def __init__(
        self,
        hosts: list[HostEntry],
        initial_host: str | None,
        start_in_tree: bool = True,
    ) -> None:
        self.hosts: list[HostEntry] = hosts
        self.view: str = 'tree' if start_in_tree else ('workspaces' if initial_host else 'hosts')
        self.host: str = initial_host or ''
        self.host_idx: int = 0
        self.host_scroll: int = 0
        self.host_filter: str = ''

        self.host_groups: list[dict[str, Any]] = []
        self.group_by: str = 'host'  # 'host' | 'window'
        self.expanded_sessions: set[str] = set()
        ws_cache, os_cache, fetched_cache = load_remote_ws_cache_detailed()
        cwds_cache, cwds_fetched_cache = load_session_cwds_cache()
        self.remote_ws_cache: dict[str, list[dict[str, Any]]] = ws_cache
        self.remote_os_cache: dict[str, str] = os_cache
        self.remote_fetched_at: dict[str, float] = fetched_cache
        self.session_cwds_cache: dict[str, dict[str, str]] = cwds_cache
        self.session_cwds_fetched_at: dict[str, float] = cwds_fetched_cache
        self.remote_syncing: bool = False
        self.connecting_hosts: set[str] = set()
        self.waking_hosts: dict[str, str] = {}
        self.connect_gens: dict[str, int] = {}
        self.custom_hosts: list[str] = []
        self.tree_error: str | None = None
        self.tree_idx: int = 0
        self.tree_scroll: int = 0
        self.tree_filter: str = ''
        self.ui_buttons: dict[str, tuple[int, int, int]] = {}
        self.ui_row_buttons: dict[int, list[tuple[str, int, int, dict[str, Any]]]] = {}
        self.ui_row_map: dict[int, int] = {}
        self.ui_row_cols: tuple[int, int] = (0, 0)
        self.ui_chevron_cols: tuple[int, int] = (0, 0)

        self.attach_target: str = 'current'
        self.attach_target_label: str = ''
        self.return_to_tree: bool = start_in_tree

        self.workspaces: list[dict[str, Any]] = []
        self.ws_loading: bool = False
        self.ws_error: str | None = None
        self.ws_idx: int = 0
        self.ws_scroll: int = 0
        self.ws_filter: str = ''

        self.tabs_items: list[dict[str, Any]] = []
        self.tabs_query: str = ''
        self.tabs_idx: int = 0
        self.tabs_scroll: int = 0
        self.tabs_action: str = 'jump'  # 'jump' (Cmd+F) | 'join_pane' (Cmd+M t)
        self.join_src_wid: int = 0
        self.join_src_label: str = ''

        self.mode: str = 'normal'
        self.input_buf: str = ''
        self.target_host: str = ''
        self.target_ws_id: str = ''
        self.target_ws_name: str = ''
        self.target_session_name: str = ''
        self.target_src_os_wid: int | None = None
        self.target_tab_idx: int | None = None
        self.snapshot_warning: str | None = None
        self.move_targets: list[dict[str, Any]] = []
        self.move_win_idx: int = 0
        self.move_win_action: str = 'move'  # 'move' | 'attach'
        self.move_tab_id: int | None = None
        self.move_tab_title: str = ''
        self.move_tab_targets: list[dict[str, Any]] = []
        self.move_tab_idx: int = 0
        self.color_idx: int = 0

        self.busy_msg: str = ''
        self.toast: str = ''
        self.toast_kind: str = 'info'

        self.fetch_gen: int = 0
        self.action_gen: int = 0
        self.should_exit: bool = False
        self.lock = threading.Lock()

        if initial_host:
            for idx, entry in enumerate(self.hosts):
                if entry.alias == initial_host:
                    self.host_idx = idx
                    break

    def prune_expired_remote_cache(self, *, now: float | None = None) -> bool:
        """Expire in-memory remote workspace and session CWD caches independently by TTL (P1-6)."""
        cur_now = time.time() if now is None else float(now)
        expired = [
            h for h in list(self.remote_ws_cache.keys())
            if self.remote_fetched_at.get(h, 0.0) <= 0.0
            or (cur_now - self.remote_fetched_at.get(h, 0.0)) > REMOTE_WS_CACHE_TTL
        ]
        for h in expired:
            self.remote_ws_cache.pop(h, None)
            self.remote_fetched_at.pop(h, None)
        expired_cwds = [
            h for h in list(self.session_cwds_cache.keys())
            if self.session_cwds_fetched_at.get(h, 0.0) <= 0.0
            or (cur_now - self.session_cwds_fetched_at.get(h, 0.0)) > SESSION_CWDS_CACHE_TTL
        ]
        for h in expired_cwds:
            self.session_cwds_cache.pop(h, None)
            self.session_cwds_fetched_at.pop(h, None)
        return bool(expired or expired_cwds)

    def host_can_wake(self, host: str) -> bool:
        target = (host or '').strip()
        if not target or shpool_mux.is_local_host(target):
            return False
        for entry in self.hosts:
            if (entry.alias or '').strip() == target:
                return bool(entry.can_wake)
        return bool(shpool_mux.is_wol_host(target))

    def filtered_tree(self) -> list[dict[str, Any]]:
        q = self.tree_filter.strip().lower()
        out: list[dict[str, Any]] = []
        if self.group_by == 'window':
            orders = shpool_state.load_session_orders_disk()
            by_win: dict[tuple[int, int], list[dict[str, Any]]] = {}
            win_current: dict[tuple[int, int], bool] = {}
            for grp in self.host_groups:
                for sess in grp.get('sessions') or []:
                    if not sess.get('attached_here'):
                        continue
                    wn = int(sess.get('win_num') or 0)
                    ow = sess.get('os_wid')
                    if not wn or not isinstance(ow, int):
                        continue
                    wk = (wn, ow)
                    by_win.setdefault(wk, []).append(sess)
                    if sess.get('in_current_win'):
                        win_current[wk] = True
            for wn, ow in sorted(by_win.keys()):
                saved_ord = orders.get(ow) or []
                raw_s = by_win[(wn, ow)]

                def _win_sess_key(s: dict[str, Any]) -> tuple[int, int, str]:
                    sn = s.get('session_name') or ''
                    if sn in saved_ord:
                        return (0, saved_ord.index(sn), '')
                    return (1, 0 if sn == '__local__' else 1, (s.get('ws_name') or '').lower())

                ordered_s = sorted(raw_s, key=_win_sess_key)
                matched_rows: list[dict[str, Any]] = []
                for sess in ordered_s:
                    host = sess.get('host') or ''
                    disp_host = display_host(host)
                    skey = sess.get('session_key') or ''
                    tabs = sess.get('tabs') or []
                    sess_hay = ' '.join([
                        host, disp_host, sess.get('ws_name') or '', sess.get('ws_id') or '',
                        'unmanaged local' if not sess.get('is_shpool') else '',
                    ]).lower()
                    sess_match = (not q) or (q in sess_hay)
                    matching_tabs = [
                        t for t in tabs
                        if not q or q in f"{t.get('title', '')} {t.get('raw_title', '')} {t.get('cwd', '')}".lower()
                    ]
                    if not sess_match and not matching_tabs:
                        continue
                    is_expanded = (skey in self.expanded_sessions) or (bool(q) and bool(matching_tabs) and not sess_match)
                    row_s = dict(sess)
                    row_s['_expanded'] = is_expanded
                    row_s['_expandable'] = bool(tabs)
                    row_s['_show_host'] = True
                    matched_rows.append(row_s)
                    if is_expanded:
                        matched_rows.extend(matching_tabs if (q and not sess_match) else tabs)
                if matched_rows:
                    out.append({
                        'kind': 'window_header',
                        'os_wid': ow,
                        'win_num': wn,
                        'is_current': bool(win_current.get((wn, ow))),
                    })
                    out.extend(matched_rows)
            return out

        seen_hosts: set[str] = set()
        for grp in self.host_groups:
            host = grp['host']
            seen_hosts.add(host)
            disp_host = display_host(host)
            host_match = bool(q) and (q in host.lower() or q in disp_host.lower())
            sessions = grp.get('sessions') or []
            is_disc = bool(grp.get('disconnected', False))
            matched_rows = []
            for sess in sessions:
                skey = sess.get('session_key') or ''
                tabs = sess.get('tabs') or []
                sess_hay = ' '.join([
                    host,
                    disp_host,
                    sess.get('ws_name') or '',
                    sess.get('ws_id') or '',
                    sess.get('summary') or '',
                    sess.get('owner_host') or '',
                    'detached' if sess.get('detached') else '',
                    'unmanaged local' if not sess.get('is_shpool') else '',
                ]).lower()
                sess_match = (not q) or host_match or (q in sess_hay)
                matching_tabs = [
                    t for t in tabs
                    if not q or host_match or q in f"{t.get('title', '')} {t.get('raw_title', '')} {t.get('cwd', '')}".lower()
                ]
                if not sess_match and not matching_tabs:
                    continue
                is_expanded = (skey in self.expanded_sessions) or (bool(q) and bool(matching_tabs) and not sess_match)
                row_s = dict(sess)
                row_s['_expanded'] = is_expanded
                row_s['_expandable'] = bool(tabs)
                matched_rows.append(row_s)
                if is_expanded:
                    matched_rows.extend(matching_tabs if (q and not sess_match) else tabs)
            if matched_rows or (
                not sessions
                and (not q or host_match or (is_disc and (q in 'disconnected' or q in 'offline')))
            ):
                attachable_ws_ids: list[str] = []
                for s in sessions:
                    wid = str(s.get('ws_id') or '').strip()
                    if s.get('is_shpool') and wid and (not s.get('attached_here') or bool(s.get('detached'))):
                        if wid not in attachable_ws_ids:
                            attachable_ws_ids.append(wid)
                out.append({
                    'kind': 'host_header',
                    'host': host,
                    'os_icon': grp.get('os_icon') or os_icon_for_host(host),
                    'session_count': len(sessions),
                    'attachable_ws_ids': attachable_ws_ids,
                    'attachable_count': len(attachable_ws_ids),
                    'disconnected': is_disc,
                    'connecting': host in self.connecting_hosts,
                    'waking': self.waking_hosts.get(host, ''),
                    'can_wake': self.host_can_wake(host),
                    'has_open': any(s.get('attached_here') for s in sessions),
                })
                out.extend(matched_rows)

        # Show configured/known disconnected (or 0-workspace) hosts directly in the main host view.
        host_entries: list[HostEntry] = list(self.hosts)
        known_aliases = {(e.alias or '').strip() for e in host_entries}
        for ch in self.custom_hosts:
            ch_s = (ch or '').strip()
            if ch_s and ch_s not in known_aliases:
                known_aliases.add(ch_s)
                host_entries.append(HostEntry(alias=ch_s))

        for entry in host_entries:
            h = (entry.alias or '').strip()
            if not h or h in seen_hosts:
                continue
            seen_hosts.add(h)
            disp_h = display_host(h)
            sub_low = (entry.subtitle or '').lower()
            is_git_only = (entry.user or '').strip().lower() == 'git'
            is_conn = h in self.connecting_hosts
            waking_txt = self.waking_hosts.get(h, '')
            if is_git_only and not is_conn and not waking_txt and (not q or (q not in h.lower() and q not in sub_low)):
                continue
            is_local = shpool_mux.is_local_host(h)
            is_probed_empty = (not is_local) and (h in self.remote_fetched_at)
            is_disc = (not is_local) and (not is_probed_empty)
            if q and not (
                q in h.lower()
                or q in disp_h.lower()
                or q in sub_low
                or (is_disc and (q in 'disconnected' or q in 'offline'))
                or (is_conn and q in 'connecting')
                or (bool(waking_txt) and q in 'waking')
            ):
                continue
            out.append({
                'kind': 'host_header',
                'host': h,
                'os_icon': os_icon_for_host(h, self.remote_os_cache.get(h, '')),
                'session_count': 0,
                'attachable_ws_ids': [],
                'attachable_count': 0,
                'disconnected': is_disc,
                'connecting': is_conn,
                'waking': waking_txt,
                'can_wake': bool(entry.can_wake) if entry.alias == h else self.host_can_wake(h),
                'has_open': False,
                'subtitle': entry.subtitle,
            })
        return out

    def attachable_ws_ids_for_host(self, host: str) -> list[str]:
        """Return ordered deduplicated `ws_id`s on `host` that are unattached or detached placeholders."""
        target = (host or '').strip()
        if not target:
            return []
        out: list[str] = []
        for grp in self.host_groups:
            if (grp.get('host') or '').strip() != target:
                continue
            for s in grp.get('sessions') or ():
                wid = str(s.get('ws_id') or '').strip()
                if s.get('is_shpool') and wid and (not s.get('attached_here') or bool(s.get('detached'))):
                    if wid not in out:
                        out.append(wid)
        return out

    def expandable_session_keys(self) -> set[str]:
        """Return session keys for all expandable sessions currently visible in the tree."""
        return {
            str(it['session_key'])
            for it in self.filtered_tree()
            if it.get('kind') == 'session' and it.get('_expandable') and it.get('session_key')
        }

    def all_sessions_expanded(self) -> bool:
        """Return True iff at least one expandable session exists and all of them are expanded."""
        exp_keys = self.expandable_session_keys()
        return bool(exp_keys) and exp_keys.issubset(self.expanded_sessions)

    def toggle_expand_all(self) -> bool:
        """Expand all visible sessions into tabs, or collapse all if all are already expanded.

        When expanding, automatically focuses the active tab of the selected session (or the
        globally focused session's active tab when cursor is on a header). When collapsing,
        snaps selection cleanly back onto the parent session row.
        Returns True when sessions are now expanded, False when collapsed (or none expandable).
        """
        items = self.filtered_tree()
        cur_item = items[self.tree_idx] if (items and 0 <= self.tree_idx < len(items)) else None
        prev_key = selection_key_for_item(cur_item)
        exp_keys = {
            str(it['session_key'])
            for it in items
            if it.get('kind') == 'session' and it.get('_expandable') and it.get('session_key')
        }
        if not exp_keys:
            return False
        if exp_keys.issubset(self.expanded_sessions):
            if self.tree_filter.strip():
                self.expanded_sessions.difference_update(exp_keys)
            else:
                self.expanded_sessions.clear()
            expanded_now = False
        else:
            self.expanded_sessions.update(exp_keys)
            expanded_now = True
        new_items = self.filtered_tree()
        if expanded_now:
            cur_kind = cur_item.get('kind') if isinstance(cur_item, dict) else None
            if cur_kind == 'session':
                skey = str(cur_item.get('session_key') or '')
                tab_idx = find_active_tab_idx(new_items, preferred_session_key=skey)
                if tab_idx is not None:
                    self.tree_idx = tab_idx
                    return True
            elif cur_kind != 'tab':
                tab_idx = find_active_tab_idx(new_items)
                if tab_idx is not None:
                    self.tree_idx = tab_idx
                    return True
        self.tree_idx = restore_selection_idx(new_items, prev_key, self.tree_idx)
        return expanded_now

    def filtered_hosts(self) -> list[HostEntry | None]:
        q = self.host_filter.strip().lower()
        matched: list[HostEntry | None] = [
            e for e in self.hosts if not q or q in e.alias.lower() or q in e.subtitle.lower()
        ]
        matched.append(None)
        return matched

    def filtered_workspaces(self) -> list[dict[str, Any]]:
        q = self.ws_filter.strip().lower()
        if not q:
            return list(self.workspaces)
        return [
            w for w in self.workspaces
            if q in (w.get('name') or '').lower()
            or q in (w.get('id') or '').lower()
            or q in (w.get('owner_host') or '').lower()
        ]

    def filtered_tabs(self) -> list[dict[str, Any]]:
        q = self.tabs_query.strip().lower()
        if not q:
            return list(self.tabs_items)
        tokens = [tok for tok in q.split() if tok]
        if not tokens:
            return list(self.tabs_items)

        def _is_subseq(needle: str, haystack: str) -> bool:
            if not needle:
                return True
            it = iter(haystack)
            return all(ch in it for ch in needle)

        scored: list[tuple[tuple[int, int, int], dict[str, Any]]] = []
        for tab in self.tabs_items:
            label = (tab.get('label') or '').lower()
            title = (tab.get('title') or '').lower()
            ws = (tab.get('ws_name') or '').lower()
            host_d = (tab.get('host_disp') or '').lower()
            host = (tab.get('host') or '').lower()
            pin = (tab.get('pin_icon') or '').lower()
            hay = f'{label} {title} {ws} {host_d} {host} {pin}'
            best_rank = 0
            matched = True
            for tok in tokens:
                if label == tok:
                    r = 0
                elif label.startswith(tok):
                    r = 1
                elif tok in label:
                    r = 2
                elif tok in ws or tok in host_d:
                    r = 3
                elif tok in title or tok in host:
                    r = 4
                elif _is_subseq(tok, label):
                    r = 5
                elif _is_subseq(tok, hay):
                    r = 6
                else:
                    matched = False
                    break
                if r > best_rank:
                    best_rank = r
            if matched:
                scored.append((
                    (best_rank, 0 if tab.get('in_current_win') else 1, int(tab.get('seq') or 0)),
                    tab,
                ))
        scored.sort(key=lambda pair: pair[0])
        return [tab for _, tab in scored]

    def os_window_choices(self, current_os_wid: int | None = None) -> list[dict[str, Any]]:
        wins_by_num: dict[int, dict[str, Any]] = {}
        for grp in self.host_groups:
            for sess in grp.get('sessions') or []:
                if not sess.get('attached_here'):
                    continue
                wn = int(sess.get('win_num') or 0)
                ow = sess.get('os_wid')
                if not wn or not isinstance(ow, int):
                    continue
                lbl = f"{display_host(sess['host'])}:{sess['ws_name']}" if sess.get('is_shpool') else 'local'
                is_cur = bool(sess.get('in_current_win')) or (current_os_wid is not None and ow == current_os_wid)
                cur_entry = wins_by_num.get(wn)
                if cur_entry is None or sess.get('is_active'):
                    wins_by_num[wn] = {
                        'win_num': wn,
                        'os_wid': ow,
                        'label': lbl,
                        'is_current': is_cur,
                    }
                elif is_cur:
                    cur_entry['is_current'] = True
        if not wins_by_num:
            return [{
                'win_num': 1,
                'os_wid': current_os_wid if current_os_wid is not None else 'current',
                'label': 'current',
                'is_current': True,
            }]
        return [wins_by_num[k] for k in sorted(wins_by_num.keys())]

    def set_toast(self, msg: str, kind: str = 'info') -> None:
        self.toast = msg
        self.toast_kind = kind
