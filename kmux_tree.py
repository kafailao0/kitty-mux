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

ICON_TABS = '\U000f04e9'      # 󰓩
ICON_PANES = '\uebc8'         # 
ICON_WIN = '\uf2d0'           # 
ICON_SYNC = '\U000f0450'      # 󰑐
ICON_DETACHED = '\U000f0338'  # 󰌸
ICON_OWNER = '\U000f0004'     # 󰀄
ICON_REMOTE = '\U000f08c0'    # 󰣀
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

REMOTE_WS_CACHE_TTL = 60.0
MAX_PASSIVE_PROBE_WORKERS = 6


def display_host(host: str) -> str:
    h = (host or '').strip()
    if not h:
        return ''
    aliases = ((mux_config.load_config().get('statusbar') or {}).get('host_aliases') or {})
    if isinstance(aliases, dict) and h in aliases and aliases[h]:
        return str(aliases[h]).strip()
    return h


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


def save_remote_ws_cache(
    by_host: dict[str, list[dict[str, Any]]],
    os_by_host: dict[str, str] | None = None,
    fetched_at_by_host: dict[str, float] | None = None,
    *,
    now: float | None = None,
) -> None:
    """Persist per-host remote workspaces preserving each host's individual ``fetched_at`` timestamp."""
    try:
        cur_now = time.time() if now is None else float(now)
        os_map = os_by_host or {}
        ts_map = fetched_at_by_host or {}
        all_hosts = set(by_host.keys()) | set(os_map.keys())
        payload: dict[str, dict[str, Any]] = {}
        for h in all_hosts:
            h_ts = float(ts_map[h]) if h in ts_map else cur_now
            payload[h] = {
                'fetched_at': h_ts,
                'ts': h_ts,
                'workspaces': by_host.get(h, []),
                'os_id': os_map.get(h, ''),
            }
        mux_json_store.atomic_write_json(mux_paths.remote_ws_cache_path(), payload, separators=(',', ':'))
    except Exception:
        pass


def list_remote_workspaces_passive(host: str) -> tuple[list[dict[str, Any]] | None, str]:
    """List remote workspaces ONLY if ControlMaster is already alive (never wakes sleeping hosts)."""
    if not host or shpool_state.is_local_host(host):
        return (None, '')
    if not shpool_state.is_control_master_alive(host):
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
    if kind == 'other_host':
        return ('other_host',)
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
        rtitle = (rt.get('title') or '').strip() or scwd or f'tab {idx + 1}'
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
            'cwd': scwd,
            'panes_count': int(rt.get('panes_count') or 1),
            'is_active': False,
        })
    return {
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


def _collect_kitty_os_windows(
    os_windows: list[Any],
    *,
    current_os_wid: int | None,
    reg_panes: dict[str, dict[str, Any]],
    reg_ws_by_key: dict[tuple[str, str], dict[str, Any]],
    snapshot_verified: bool,
    host_os: dict[str, str],
) -> tuple[dict[str, list[dict[str, Any]]], set[tuple[str, str]], set[str]]:
    by_host: dict[str, list[dict[str, Any]]] = {}
    open_ws_keys: set[tuple[str, str]] = set()
    focused_hosts: set[str] = set()
    win_num = 0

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
        is_current = (current_os_wid is not None and ow_id == current_os_wid) or (
            current_os_wid is None and bool(ow.get('is_focused'))
        )

        shpool_groups: dict[tuple[str, str], dict[str, Any]] = {}
        local_group: dict[str, Any] | None = None

        for t in tabs:
            t_id = t.get('id')
            t_active = bool(t.get('is_active'))
            t_title = (t.get('title') or '').strip()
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
                ros = (uv.get('remote_os') or '').strip().lower()
                if h and ros and not host_os.get(h):
                    host_os[h] = ros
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
                grp = shpool_groups.get(key)
                if grp is None:
                    sname = shpool_state.make_kitty_session_name(found_host, found_ws_id)
                    grp = {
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
                        'ws_name': found_ws_name or found_ws_id,
                        'session_name': sname,
                        'color': shpool_state.get_or_assign_session_color(sname),
                        'tab_id': t_id,
                        'tabs_count': 0,
                        'panes_count': 0,
                        'is_active': False,
                        'is_focused': False,
                        'detached': is_placeholder,
                        'owner_host': '',
                        'summary': '',
                        'tabs': [],
                    }
                    shpool_groups[key] = grp
                tab_idx_in_sess = len(grp['tabs'])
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
                    'title': t_title or short_cwd(found_cwd) or f'tab {tab_idx_in_sess + 1}',
                    'cwd': short_cwd(found_cwd),
                    'panes_count': p_count,
                    'is_active': t_active,
                })
                grp['tabs_count'] += 1
                grp['panes_count'] += p_count
                if is_placeholder:
                    grp['detached'] = True
                if t_active:
                    grp['is_active'] = True
                    grp['is_focused'] = is_current
                    grp['tab_id'] = t_id
                    if is_current:
                        focused_hosts.add(found_host)
                if found_cwd and (t_active or not grp['summary']):
                    grp['summary'] = short_cwd(found_cwd)
                elif t_title and not grp['summary']:
                    grp['summary'] = t_title
            else:
                if local_group is None:
                    local_group = {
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
                        'tab_id': t_id,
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
                tab_idx_in_sess = len(local_group['tabs'])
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
                    'title': t_title or f'tab {tab_idx_in_sess + 1}',
                    'cwd': '',
                    'panes_count': p_count,
                    'is_active': t_active,
                })
                local_group['tabs_count'] += 1
                local_group['panes_count'] += p_count
                if t_active:
                    local_group['is_active'] = True
                    local_group['is_focused'] = is_current
                    local_group['tab_id'] = t_id
                    if is_current:
                        focused_hosts.add('local')
                if t_title and t_title not in local_group['titles']:
                    local_group['titles'].append(t_title)

        for grp in shpool_groups.values():
            by_host.setdefault(grp['host'], []).append(grp)
        if local_group is not None:
            local_group['summary'] = ', '.join(local_group['titles'][:2])
            by_host.setdefault('local', []).append(local_group)

    return (by_host, open_ws_keys, focused_hosts)


def query_host_tree(
    current_os_wid: int | None = None,
    remote_ws_by_host: dict[str, list[dict[str, Any]]] | None = None,
    remote_os_by_host: dict[str, str] | None = None,
    *,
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

    host_os: dict[str, str] = dict(remote_os_by_host or {})
    by_host, open_ws_keys, focused_hosts = _collect_kitty_os_windows(
        os_windows if isinstance(os_windows, list) else [],
        current_os_wid=current_os_wid,
        reg_panes=reg_panes,
        reg_ws_by_key=reg_ws_by_key,
        snapshot_verified=snapshot_verified,
        host_os=host_os,
    )

    def _add_unattached(host: str, ws: dict[str, Any]) -> None:
        wid = str(ws.get('id') or '').strip()
        if not wid or (host, wid) in open_ws_keys:
            return
        by_host.setdefault(host, []).append(_build_unattached_session(host, ws))

    local_rows, local_err = shpool_mux.list_workspaces('local')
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
        self.remote_ws_cache: dict[str, list[dict[str, Any]]] = ws_cache
        self.remote_os_cache: dict[str, str] = os_cache
        self.remote_fetched_at: dict[str, float] = fetched_cache
        self.remote_syncing: bool = False
        self.tree_error: str | None = None
        self.tree_idx: int = 0
        self.tree_scroll: int = 0
        self.tree_filter: str = ''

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
        """Expire in-memory remote workspace cache entries older than REMOTE_WS_CACHE_TTL (P1-6)."""
        cur_now = time.time() if now is None else float(now)
        expired = [
            h for h in list(self.remote_ws_cache.keys())
            if self.remote_fetched_at.get(h, 0.0) <= 0.0
            or (cur_now - self.remote_fetched_at.get(h, 0.0)) > REMOTE_WS_CACHE_TTL
        ]
        for h in expired:
            self.remote_ws_cache.pop(h, None)
            self.remote_fetched_at.pop(h, None)
        return bool(expired)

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
                        if not q or q in f"{t.get('title', '')} {t.get('cwd', '')}".lower()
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
            if not q or 'other' in q or 'host' in q or not out:
                out.append({'kind': 'other_host'})
            return out

        for grp in self.host_groups:
            host = grp['host']
            disp_host = display_host(host)
            host_match = bool(q) and (q in host.lower() or q in disp_host.lower())
            matched_rows = []
            for sess in grp.get('sessions') or []:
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
                    if not q or host_match or q in f"{t.get('title', '')} {t.get('cwd', '')}".lower()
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
            if matched_rows:
                out.append({
                    'kind': 'host_header',
                    'host': host,
                    'os_icon': grp.get('os_icon') or os_icon_for_host(host),
                    'session_count': len(grp.get('sessions') or []),
                })
                out.extend(matched_rows)
        if not q or 'other' in q or 'host' in q or not out:
            out.append({'kind': 'other_host'})
        return out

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

    def os_window_choices(self) -> list[dict[str, Any]]:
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
                cur_entry = wins_by_num.get(wn)
                if cur_entry is None or sess.get('is_active'):
                    wins_by_num[wn] = {
                        'win_num': wn,
                        'os_wid': ow,
                        'label': lbl,
                        'is_current': bool(sess.get('in_current_win')),
                    }
        return [wins_by_num[k] for k in sorted(wins_by_num.keys())]

    def set_toast(self, msg: str, kind: str = 'info') -> None:
        self.toast = msg
        self.toast_kind = kind
