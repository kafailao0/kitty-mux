"""Server-backed window-level workspace multiplexing for Kitty + shpool.

Each remote workspace maps 1-to-1 to a dedicated Kitty OS window and stores its
tab/split layout as an atomic JSON manifest on the remote host:
    ~/.local/state/shpool-mux/workspaces/<ws_id>.json

Each pane inside a workspace attaches to an opaque internal shpool PTY
(`ws_<ws_id>_p<N>`). Single-client hand-off is enforced via `(owner_client_id,
generation)` so a taken-over client can never overwrite the active client's
layout and instead transitions into the Catppuccin "Taken over" reconnect screen.
"""

from __future__ import annotations

from contextlib import suppress
import json
import os
import re
import shlex
import subprocess
import sys
import time
from typing import Any

from . import config as mux_config
from . import manifest
from . import registry
from . import remote_context
from . import ssh_util
from . import zmx

WORKSPACE_DIR_REMOTE = '$HOME/.local/state/kitty-mux/workspaces'
WORKSPACE_DIR_LOCAL = os.path.expanduser('~/.local/state/kitty-mux/workspaces')
LOCAL_HOST_ALIAS = ssh_util.LOCAL_HOST_ALIAS
_PKG_DIR = os.path.dirname(os.path.realpath(__file__))
SHPOOL_SSH_SCRIPT = manifest.SHPOOL_SSH_SCRIPT
REATTACH_SCRIPT = manifest.REATTACH_SCRIPT
PYTHON_BIN = manifest.PYTHON_BIN
SSH_BIN = ssh_util.get_ssh_bin()

is_local_host = ssh_util.is_local_host
find_local_zmx = zmx.find_local_zmx
find_local_shpool = zmx.find_local_zmx
local_shpool_env = zmx.local_zmx_env
get_client_identity = registry.get_client_identity
make_workspace_id = manifest.make_workspace_id
make_pty_name = zmx.make_pty_name
_default_single_pane_layout = manifest.default_single_pane_layout
make_initial_workspace = manifest.make_initial_workspace
_remap_pairs = manifest.remap_pairs
_prune_pairs = manifest.prune_pairs
_normalize_pairs_root = manifest.normalize_pairs_root
prune_dead_panes = manifest.prune_dead_panes


def read_local_workspace_owners() -> dict[str, dict[str, Any]]:
    """Fast local read of ~/.local/state/kitty-mux/workspaces/*.json (no subprocess)."""
    owners: dict[str, dict[str, Any]] = {}
    if not os.path.isdir(WORKSPACE_DIR_LOCAL):
        return owners
    try:
        for entry in os.listdir(WORKSPACE_DIR_LOCAL):
            if not entry.endswith('.json') or entry.startswith('.'):
                continue
            full = os.path.join(WORKSPACE_DIR_LOCAL, entry)
            with suppress(Exception):
                with open(full, encoding='utf-8') as f:
                    d = json.load(f)
                wid = d.get('id')
                if wid:
                    owners[wid] = {
                        'owner_client_id': d.get('owner_client_id', ''),
                        'owner_host': d.get('owner_host', ''),
                        'name': d.get('name', ''),
                        'generation': int(d.get('generation') or 0),
                    }
    except OSError:
        pass
    return owners


# --- Remote SSH JSON operations (stateless, zero daemon) ---

_REMOTE_PY_HELPER = r'''
import glob, json, os, re, subprocess, sys, tempfile, time

op = sys.argv[1]
ws_dir = os.path.expanduser('~/.local/state/kitty-mux/workspaces')
os.makedirs(ws_dir, mode=0o700, exist_ok=True)

def find_zmx():
    for cand in (
        os.path.expanduser('~/.local/bin/zmx'),
        os.path.expanduser('~/.cargo/bin/zmx'),
        '/opt/homebrew/bin/zmx',
        '/usr/local/bin/zmx',
        '/usr/bin/zmx',
    ):
        if os.path.exists(cand) and os.access(cand, os.X_OK):
            return cand
    return 'zmx'

def zmx_list_map():
    env = dict(os.environ)
    env.setdefault('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')
    try:
        res = subprocess.run([find_zmx(), 'list'], capture_output=True, text=True, timeout=3, env=env)
        if res.returncode != 0:
            return {}
        out = {}
        for line in res.stdout.splitlines():
            s = line.strip()
            if not s or s.startswith('no sessions found'):
                continue
            kv = {}
            for tok in s.split():
                if '=' in tok:
                    k, v = tok.split('=', 1)
                    kv[k] = v
            name = kv.get('name', '').strip()
            if not name:
                continue
            try:
                clients = int(kv.get('clients', '0'))
            except ValueError:
                clients = 0
            out[name] = 'attached' if clients > 0 else 'detached'
        return out
    except Exception:
        return {}

def atomic_write(path, data):
    fd, tmp = tempfile.mkstemp(dir=ws_dir, prefix='.tmp-', suffix='.json')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, separators=(',', ':'))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

def ws_path(ws_id):
    safe = ''.join(ch for ch in ws_id if ch.isalnum() or ch in '_-')
    if not safe:
        raise ValueError('invalid workspace id')
    return os.path.join(ws_dir, f'{safe}.json')

if op == 'list':
    live = zmx_list_map()
    items = []
    for p in sorted(glob.glob(os.path.join(ws_dir, '*.json'))):
        try:
            with open(p, encoding='utf-8') as f:
                d = json.load(f)
            tabs = d.get('tabs') or []
            panes = [pn for t in tabs for pn in (t.get('panes') or [])]
            live_cnt = sum(1 for pn in panes if pn.get('shpool_session') in live)
            att_cnt = sum(1 for pn in panes if 'attached' in live.get(pn.get('shpool_session', ''), '').lower())
            tabs_summary = []
            for t_idx, t in enumerate(tabs):
                t_panes = t.get('panes') or []
                t_cwd = ''
                for pn in t_panes:
                    if pn.get('cwd'):
                        t_cwd = str(pn['cwd'])
                        break
                tabs_summary.append({
                    'idx': t_idx,
                    'title': (t.get('title') or '').strip(),
                    'cwd': t_cwd,
                    'panes_count': len(t_panes),
                })
            items.append({
                'id': d.get('id', os.path.splitext(os.path.basename(p))[0]),
                'name': d.get('name', ''),
                'tabs_count': len(tabs),
                'panes_count': len(panes),
                'live_panes': live_cnt,
                'attached_panes': att_cnt,
                'owner_client_id': d.get('owner_client_id', ''),
                'owner_host': d.get('owner_host', ''),
                'generation': int(d.get('generation') or 0),
                'updated_at': float(d.get('updated_at') or 0.0),
                'tabs': tabs_summary,
            })
        except Exception:
            continue
    items.sort(key=lambda x: (-x['updated_at'], x['name'].lower()))
    os_id = ''
    try:
        if os.path.exists('/etc/os-release'):
            with open('/etc/os-release', encoding='utf-8') as f:
                for line in f:
                    if line.startswith('ID='):
                        os_id = re.sub(r'[^a-zA-Z0-9._-]', '', line.split('=', 1)[1]).lower()
                        break
        if not os_id:
            os_id = os.uname().sysname.lower()
    except Exception:
        os_id = ''
    print(json.dumps({'ok': True, 'os_id': os_id, 'workspaces': items, 'live_sessions': sorted(live.keys())}))

elif op == 'create':
    payload = json.loads(sys.stdin.read())
    p = ws_path(payload['id'])
    atomic_write(p, payload)
    print(json.dumps({'ok': True, 'workspace': payload}))

elif op == 'claim':
    ws_id, client_id, owner_host = sys.argv[2], sys.argv[3], sys.argv[4]
    p = ws_path(ws_id)
    if not os.path.exists(p):
        print(json.dumps({'ok': False, 'error': 'not_found'}))
        sys.exit(0)
    with open(p, encoding='utf-8') as f:
        d = json.load(f)
    # Validate identity fields BEFORE mutating owner/generation on disk (B1-1c / C-5)
    _id_re = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z')
    _sess_re = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.@:-]{0,127}\Z')
    _err = ''
    _non_empty_tabs = 0
    if not isinstance(d, dict) or not isinstance(d.get('id'), str) or not _id_re.match(d['id']) or d['id'] != ws_id:
        _err = 'invalid workspace id'
    elif not isinstance(d.get('tabs'), list) or len(d['tabs']) > 256:
        _err = 'tabs must be a list (max 256)'
    else:
        for _t in d['tabs']:
            if not isinstance(_t, dict) or not isinstance(_t.get('panes'), list) or len(_t['panes']) > 128:
                _err = 'invalid tab entry'
                break
            _seen_p = set()
            for _pn in _t['panes']:
                if not isinstance(_pn, dict):
                    _err = 'invalid pane entry'
                    break
                _pid = _pn.get('id')
                _ps = _pn.get('shpool_session')
                if isinstance(_pid, bool) or not isinstance(_pid, int) or _pid < 1 or _pid in _seen_p:
                    _err = 'invalid pane id'
                    break
                _seen_p.add(_pid)
                if not isinstance(_ps, str) or not _sess_re.match(_ps):
                    _err = 'invalid pane session'
                    break
            if _err:
                break
            if _seen_p:
                _non_empty_tabs += 1
        if not _err and _non_empty_tabs == 0:
            _err = 'workspace has no valid panes'
    if _err:
        print(json.dumps({'ok': False, 'error': 'invalid_manifest: ' + _err}))
        sys.exit(0)
    d['owner_client_id'] = client_id
    d['owner_host'] = owner_host
    d['generation'] = int(d.get('generation') or 0) + 1
    d['updated_at'] = time.time()
    atomic_write(p, d)
    live = sorted(zmx_list_map().keys())
    print(json.dumps({'ok': True, 'workspace': d, 'live_sessions': live}))

elif op == 'save':
    expected_client = sys.argv[2]
    payload = json.loads(sys.stdin.read())
    p = ws_path(payload['id'])
    if os.path.exists(p):
        with open(p, encoding='utf-8') as f:
            cur = json.load(f)
        cur_owner = cur.get('owner_client_id', '')
        if cur_owner and expected_client and cur_owner != expected_client:
            print(json.dumps({
                'ok': False,
                'error': 'taken_over',
                'owner_client_id': cur_owner,
                'owner_host': cur.get('owner_host', ''),
                'generation': int(cur.get('generation') or 0),
            }))
            sys.exit(0)
        # Preserve server-side renamed name if client didn't explicitly override
        if cur.get('name') and not payload.get('_force_name'):
            payload['name'] = cur['name']
        payload['generation'] = max(int(cur.get('generation') or 0), int(payload.get('generation') or 0))
    payload.pop('_force_name', None)
    payload['updated_at'] = time.time()
    atomic_write(p, payload)
    print(json.dumps({'ok': True, 'name': payload.get('name', '')}))

elif op == 'rename':
    ws_id, new_name = sys.argv[2], sys.argv[3]
    p = ws_path(ws_id)
    if not os.path.exists(p):
        print(json.dumps({'ok': False, 'error': 'not_found'}))
        sys.exit(0)
    with open(p, encoding='utf-8') as f:
        d = json.load(f)
    d['name'] = new_name
    d['updated_at'] = time.time()
    atomic_write(p, d)
    print(json.dumps({'ok': True, 'workspace': d}))

elif op == 'kill':
    ws_id = sys.argv[2]
    p = ws_path(ws_id)
    sessions = []
    if os.path.exists(p):
        with open(p, encoding='utf-8') as f:
            d = json.load(f)
        for t in d.get('tabs') or []:
            for pn in t.get('panes') or []:
                s = pn.get('shpool_session')
                if s and s not in sessions:
                    sessions.append(s)
        try:
            os.unlink(p)
        except OSError:
            pass
    if sessions:
        env = dict(os.environ)
        env.setdefault('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')
        subprocess.run([find_zmx(), 'kill', '--force', *sessions], capture_output=True, text=True, timeout=4, env=env)
    print(json.dumps({'ok': True, 'killed': sessions}))

elif op == 'prune':
    live_map = zmx_list_map()
    referenced = set()
    for p in glob.glob(os.path.join(ws_dir, '*.json')):
        try:
            with open(p, encoding='utf-8') as f:
                d = json.load(f)
            for t in d.get('tabs') or []:
                for pn in t.get('panes') or []:
                    s = pn.get('shpool_session')
                    if s:
                        referenced.add(s)
        except Exception:
            continue
    orphans = sorted(s for s in live_map.keys() if s.startswith('kmux_') and s not in referenced)
    if orphans:
        env = dict(os.environ)
        env.setdefault('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')
        subprocess.run([find_zmx(), 'kill', '--force', *orphans], capture_output=True, text=True, timeout=4, env=env)
    print(json.dumps({'ok': True, 'pruned': orphans}))

elif op == 'delete_if_owner':
    ws_id, expected_client = sys.argv[2], sys.argv[3]
    p = ws_path(ws_id)
    if not os.path.exists(p):
        print(json.dumps({'ok': True, 'deleted': False}))
        sys.exit(0)
    with open(p, encoding='utf-8') as f:
        cur = json.load(f)
    cur_owner = cur.get('owner_client_id', '')
    if cur_owner and expected_client and cur_owner != expected_client:
        print(json.dumps({
            'ok': False,
            'error': 'taken_over',
            'owner_client_id': cur_owner,
            'owner_host': cur.get('owner_host', ''),
        }))
        sys.exit(0)
    # Never delete a workspace manifest if any of its zmx PTYs are still alive
    # (e.g., user detached by closing the OS window with Cmd+Shift+W or the red X button).
    live_map = zmx_list_map()
    prefixes = (f'kmux_{ws_id}_p', f'ws_{ws_id}_p')
    live_for_ws = [s for s in live_map.keys() if s.startswith(prefixes)]
    if not live_for_ws:
        for t in cur.get('tabs') or []:
            for pn in t.get('panes') or []:
                s = pn.get('shpool_session')
                if s and s in live_map:
                    live_for_ws.append(s)
    if live_for_ws:
        print(json.dumps({'ok': True, 'deleted': False, 'reason': 'live_sessions', 'live_count': len(live_for_ws)}))
        sys.exit(0)
    try:
        os.unlink(p)
    except OSError:
        pass
    print(json.dumps({'ok': True, 'deleted': True}))

elif op == 'owner':
    ws_id = sys.argv[2]
    p = ws_path(ws_id)
    if not os.path.exists(p):
        print(json.dumps({'ok': True, 'exists': False}))
        sys.exit(0)
    with open(p, encoding='utf-8') as f:
        cur = json.load(f)
    print(json.dumps({
        'ok': True,
        'exists': True,
        'name': cur.get('name', ''),
        'owner_client_id': cur.get('owner_client_id', ''),
        'owner_host': cur.get('owner_host', ''),
        'generation': int(cur.get('generation') or 0),
    }))
'''


def maybe_wake_host(host: str, quiet: bool = True) -> bool:
    """Wake a sleeping LAN host via shpool_ssh's Wake-on-LAN support before explicit SSH ops."""
    try:
        cfg_dir = os.path.expanduser('~/.config/kitty')
        if cfg_dir not in sys.path:
            sys.path.insert(0, cfg_dir)
        if _PKG_DIR not in sys.path:
            sys.path.insert(0, _PKG_DIR)
        from kitty_mux import ssh as shpool_ssh
        return bool(shpool_ssh._maybe_wake_host(host, SSH_BIN, force=False, quiet=quiet))
    except Exception:
        return False


def _run_remote_mux(
    host: str,
    op_args: list[str],
    stdin_payload: dict[str, Any] | None = None,
    timeout: float = 5.0,
    batch_mode: bool = False,
    allow_wake: bool = True,
) -> tuple[bool, dict[str, Any], str]:
    inp = json.dumps(stdin_payload) if stdin_payload is not None else ''
    if is_local_host(host):
        try:
            res = subprocess.run(
                [PYTHON_BIN, '-c', _REMOTE_PY_HELPER, *op_args],
                input=inp,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=local_shpool_env(),
                check=False,
            )
        except Exception as err:
            return (False, {}, str(err))
        if res.returncode != 0:
            err = (res.stderr or res.stdout or '').strip()
            return (False, {}, err or f'local mux exited {res.returncode}')
        raw = (res.stdout or '').strip()
        if not raw:
            return (False, {}, 'empty response from local mux')
        try:
            data = json.loads(raw.splitlines()[-1])
            return (bool(data.get('ok', False)), data, str(data.get('error') or ''))
        except Exception as err:
            return (False, {}, f'invalid json: {err}')

    if allow_wake and not batch_mode:
        maybe_wake_host(host, quiet=True)
    quoted_args = ' '.join(shlex.quote(a) for a in op_args)
    remote_cmd = f'python3 -c {shlex.quote(_REMOTE_PY_HELPER)} {quoted_args}'
    try:
        ssh_cmd = ssh_util.ssh_argv(
            host,
            remote_cmd,
            disable_tty=True,
            batch_mode=batch_mode,
            connect_timeout=4,
        )
    except ValueError as err:
        return (False, {}, str(err))
    try:
        res = subprocess.run(
            ssh_cmd,
            input=inp,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except Exception as err:
        return (False, {}, str(err))
    if res.returncode != 0:
        err = (res.stderr or res.stdout or '').strip()
        return (False, {}, err or f'ssh exited {res.returncode}')
    raw = (res.stdout or '').strip()
    if not raw:
        return (False, {}, 'empty response from remote')
    try:
        data = json.loads(raw.splitlines()[-1])
        return (bool(data.get('ok', False)), data, str(data.get('error') or ''))
    except Exception as err:
        return (False, {}, f'invalid json: {err}')


def list_workspaces(host: str, timeout: float = 12.0) -> tuple[list[dict[str, Any]], str | None]:
    ok, data, err = _run_remote_mux(host, ['list'], timeout=timeout)
    if not ok:
        return ([], err or 'failed to list workspaces')
    out: list[dict[str, Any]] = []
    for item in (data.get('workspaces') or []):
        clean = manifest.sanitize_workspace_list_row(item)
        if clean is not None:
            out.append(clean)
    return (out, None)


def create_workspace(
    host: str,
    name: str,
    client_id: str | None = None,
    owner_host: str | None = None,
    initial_cwd: str = '',
) -> tuple[dict[str, Any] | None, str | None]:
    cid, ohost = get_client_identity()
    try:
        ws = manifest.validate_manifest(
            make_initial_workspace(
                name=name,
                client_id=client_id or cid,
                owner_host=owner_host or ohost,
                initial_cwd=initial_cwd,
            )
        )
    except manifest.ManifestValidationError as verr:
        return (None, f'invalid workspace manifest: {verr}')
    ok, data, err = _run_remote_mux(host, ['create'], stdin_payload=ws, timeout=6.0)
    if not ok:
        return (None, err or 'failed to create workspace')
    raw_ws = data.get('workspace') or ws
    try:
        validated = manifest.validate_manifest(raw_ws)
    except manifest.ManifestValidationError as verr:
        return (None, f'invalid workspace manifest: {verr}')
    return (validated, None)


def claim_workspace(
    host: str,
    ws_id: str,
    client_id: str | None = None,
    owner_host: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    try:
        valid_ws_id = manifest.validate_ws_id(ws_id)
    except manifest.ManifestValidationError as verr:
        return (None, str(verr))
    cid, ohost = get_client_identity()
    ok, data, err = _run_remote_mux(
        host,
        ['claim', valid_ws_id, client_id or cid, owner_host or ohost],
        timeout=6.0,
    )
    if not ok:
        return (None, err or 'failed to claim workspace')
    ws = data.get('workspace')
    if not isinstance(ws, dict):
        return (None, 'missing workspace payload')
    try:
        validated = manifest.validate_manifest(ws)
    except manifest.ManifestValidationError as verr:
        return (None, f'invalid workspace manifest: {verr}')
    if validated['id'] != valid_ws_id:
        return (None, f'manifest id mismatch: expected {valid_ws_id!r}, got {validated["id"]!r}')
    live_set = set(data.get('live_sessions') or ())
    pruned = prune_dead_panes(validated, live_set)
    return (pruned, None)


def save_workspace(
    host: str,
    ws_data: dict[str, Any],
    expected_client_id: str,
    timeout: float = 4.0,
) -> tuple[bool, dict[str, Any], str]:
    force_name = bool(ws_data.get('_force_name')) if isinstance(ws_data, dict) else False
    try:
        clean = manifest.validate_manifest(ws_data)
    except manifest.ManifestValidationError as verr:
        return (False, {}, f'invalid workspace manifest: {verr}')
    if force_name:
        clean['_force_name'] = True
    return _run_remote_mux(
        host,
        ['save', expected_client_id],
        stdin_payload=clean,
        timeout=timeout,
        batch_mode=True,
    )


def rename_workspace(host: str, ws_id: str, new_name: str) -> tuple[bool, str]:
    clean = manifest.sanitize_display_str(new_name, max_len=128, default='')
    if not clean:
        return (False, 'workspace name cannot be empty')
    try:
        valid_ws_id = manifest.validate_ws_id(ws_id)
    except manifest.ManifestValidationError as verr:
        return (False, str(verr))
    ok, _data, err = _run_remote_mux(host, ['rename', valid_ws_id, clean], timeout=5.0)
    return (ok, '' if ok else (err or 'rename failed'))


def kill_workspace(host: str, ws_id: str) -> tuple[bool, str]:
    ok, data, err = _run_remote_mux(host, ['kill', ws_id], timeout=6.0)
    if not ok:
        return (False, err or 'kill failed')
    killed = data.get('killed') or []
    return (True, f'Killed workspace ({len(killed)} pane(s))')


def prune_orphan_sessions(host: str) -> tuple[bool, list[str], str]:
    """Kill any orphaned `kmux_*` zmx sessions on `host` not referenced by a workspace JSON."""
    ok, data, err = _run_remote_mux(host, ['prune'], timeout=6.0)
    if not ok:
        return (False, [], err or 'prune failed')
    pruned = data.get('pruned') or []
    return (True, [str(x) for x in pruned], '')


def delete_workspace_if_owner(host: str, ws_id: str, expected_client_id: str) -> tuple[bool, dict[str, Any], str]:
    return _run_remote_mux(
        host,
        ['delete_if_owner', ws_id, expected_client_id],
        timeout=4.0,
        batch_mode=True,
    )


def get_workspace_owner(host: str, ws_id: str) -> tuple[bool, dict[str, Any], str]:
    return _run_remote_mux(host, ['owner', ws_id], timeout=3.5, batch_mode=True)


# --- Kitty TabManager <-> Workspace JSON serialization ---

def _tab_belongs_to_session(
    tab: Any,
    session_name: str,
    host: str,
    ws_id: str,
    shpool_state_mod: Any,
) -> bool:
    """Return True if `tab` belongs to the workspace `(host, ws_id)` / `session_name`."""
    t_sname = shpool_state_mod.tab_session_name(tab)
    if t_sname:
        return t_sname == session_name
    for w in getattr(tab, 'windows', ()):
        if getattr(w, 'destroyed', False):
            continue
        ident = registry.resolve_pane_identity(w)
        if ident and ident.get('host') == host and ident.get('ws_id') == ws_id:
            return True
    return False


def _tag_session_windows(tabs: list[Any], session_name: str) -> None:
    """Ensure every tab and live window in `tabs` has `created_in_session_name = session_name`."""
    for t in tabs:
        if (getattr(t, 'created_in_session_name', None) or '') != session_name:
            with suppress(Exception):
                t.created_in_session_name = session_name
        for w in getattr(t, 'windows', ()):
            if getattr(w, 'destroyed', False):
                continue
            if (getattr(w, 'created_in_session_name', None) or '') != session_name:
                with suppress(Exception):
                    w.created_in_session_name = session_name


def serialize_tab_manager_to_workspace(
    tm: Any,
    ws_meta: dict[str, Any],
    shpool_state_mod: Any,
) -> dict[str, Any] | None:
    """Serialize a live workspace session inside `tm` into a server-ready workspace JSON."""
    host = ws_meta['host']
    ws_id = ws_meta['ws_id']
    sname = (ws_meta.get('session_name') or '').strip() or shpool_state_mod.make_kitty_session_name(host, ws_id)
    tabs_out: list[dict[str, Any]] = []
    max_seq = int(ws_meta.get('next_pane_seq') or 1)
    active_tab = getattr(tm, 'active_tab', None)
    active_tab_idx = 0

    # Non-blocking lookup of cached per-session CWDs and foreground commands
    cached_cwds: dict[str, str] = {}
    cached_cmds: dict[str, tuple[str, str]] = {}
    with suppress(Exception):
        tmod = sys.modules.get('kitty_mux.telemetry')
        if tmod is not None and hasattr(tmod, 'get_host_telemetry'):
            tm_metrics = tmod.get_host_telemetry(host)
            if isinstance(tm_metrics, dict):
                if isinstance(tm_metrics.get('session_cwds'), dict):
                    cached_cwds.update(tm_metrics['session_cwds'])
                if isinstance(tm_metrics.get('session_cmds'), dict):
                    cached_cmds.update(tm_metrics['session_cmds'])
    with suppress(Exception):
        tbmod = sys.modules.get('kitty_mux.tab_bar')
        if tbmod is not None:
            if hasattr(tbmod, 'get_cached_session_cwds'):
                cached_cwds.update(tbmod.get_cached_session_cwds(host))
            if hasattr(tbmod, 'get_cached_session_cmds'):
                cached_cmds.update(tbmod.get_cached_session_cmds(host))

    for tab in getattr(tm, 'tabs', ()):
        if not _tab_belongs_to_session(tab, sname, host, ws_id, shpool_state_mod):
            continue
        win_list = [w for w in getattr(tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
        panes: list[dict[str, Any]] = []
        id_map: dict[int, int] = {}
        active_win = getattr(tab, 'active_window', None)
        active_pid = 1

        for w in win_list:
            if registry.is_placeholder_window(w):
                continue
            uv = getattr(w, 'user_vars', None) or {}
            ctx = remote_context.detect_remote_context(w)
            sess = (ctx.get('session') or '').strip()
            if not sess:
                continue
            if not zmx.is_valid_session_name(sess):
                with suppress(Exception):
                    from kitty.utils import log_error
                    log_error(f'kitty_mux: skipping pane with invalid session name {sess!r} during serialize')
                continue
            m = re.search(r'_p(\d+)$', sess)
            if m:
                max_seq = max(max_seq, int(m.group(1)) + 1)
            norm_id = len(panes) + 1
            id_map[w.id] = norm_id
            if active_win is not None and w.id == active_win.id:
                active_pid = norm_id
            pane_cwd = (cached_cwds.get(sess) or ctx.get('cwd') or '').strip()
            pane_obj: dict[str, Any] = {
                'id': norm_id,
                'shpool_session': sess,
                'cwd': pane_cwd,
            }
            pin_icon = (uv.get('pin_icon') or '').strip()
            if pin_icon and not manifest.has_control_chars(pin_icon):
                pane_obj['pin_icon'] = pin_icon
            cmd_info = cached_cmds.get(sess)
            if cmd_info:
                res_cmd = mux_config.resolve_resurrect_command(cmd_info[0], cmd_info[1])
                if res_cmd:
                    pane_obj['cmd'] = res_cmd
                else:
                    pf_cmd = mux_config.resolve_prefill_command(cmd_info[0], cmd_info[1])
                    if pf_cmd:
                        pane_obj['prefill_cmd'] = pf_cmd
            panes.append(pane_obj)

        if not panes:
            continue

        if tab is active_tab:
            active_tab_idx = len(tabs_out)

        cur_layout = getattr(tab, 'current_layout', None)
        layout_name = getattr(tab, '_current_layout_name', '') or getattr(cur_layout, 'name', '') or 'splits:split_axis=vertical'
        if layout_name == 'splits':
            layout_name = 'splits:split_axis=vertical'

        # Extract Splits layout state even if currently zoomed in stack layout
        splits_layout = None
        if cur_layout is not None and getattr(cur_layout, 'name', '') == 'splits':
            splits_layout = cur_layout
        else:
            for cand in getattr(tab, 'enabled_layouts', ()) or ():
                if getattr(cand, 'name', '') == 'splits':
                    splits_layout = cand
                    break

        lstate: dict[str, Any]
        if splits_layout is not None and hasattr(splits_layout, 'layout_state'):
            try:
                raw_state = splits_layout.layout_state()
                remapped_pairs = _remap_pairs(raw_state.get('pairs'), id_map)
                pane_ids = [p['id'] for p in panes]
                groups = [{'id': pid, 'window_ids': [pid]} for pid in pane_ids]
                active_g_idx = pane_ids.index(active_pid) if active_pid in pane_ids else 0
                lstate = {
                    'pairs': _normalize_pairs_root(remapped_pairs, pane_ids),
                    'opts': raw_state.get('opts') or {
                        'split_axis': 'vertical',
                        'equalize_on_window_close': 'n',
                        'proportional': 'n',
                    },
                    'class': 'Splits',
                    'all_windows': {
                        'active_group_idx': active_g_idx,
                        'active_group_history': [],
                        'window_groups': groups,
                    },
                    'last_used_layout': 'splits:split_axis=vertical',
                }
            except Exception:
                lstate = _default_single_pane_layout(active_pid)
        else:
            lstate = _default_single_pane_layout(active_pid)

        explicit_title = (getattr(tab, 'name', '') or '').strip()
        tabs_out.append({
            'title': explicit_title,
            'layout_name': layout_name,
            'layout_state': lstate,
            'active_pane_id': active_pid,
            'panes': panes,
        })

    if not tabs_out:
        return None

    ws_meta['next_pane_seq'] = max_seq
    return manifest.validate_manifest({
        'version': 1,
        'id': ws_id,
        'name': ws_meta.get('ws_name') or ws_id,
        'owner_client_id': ws_meta['client_id'],
        'owner_host': ws_meta['owner_host'],
        'generation': int(ws_meta.get('generation') or 1),
        'updated_at': time.time(),
        'next_pane_seq': max_seq,
        'active_tab_idx': max(0, min(active_tab_idx, len(tabs_out) - 1)),
        'tabs': tabs_out,
    })


def open_workspace_in_new_os_window(
    boss: Any,
    host: str,
    ws_data: dict[str, Any],
    shpool_state_mod: Any,
    client_id: str | None = None,
    owner_host: str | None = None,
) -> int | None:
    """Open a claimed remote workspace in a new dedicated Kitty OS window (programmatic Session)."""
    from kitty.fast_data_types import focus_os_window, get_options
    from kitty.session import append_to_session_history

    cid, ohost = get_client_identity()
    eff_cid = client_id or cid
    try:
        clean_ws = manifest.validate_manifest(ws_data)
        ws_id = clean_ws['id']
        ws_name = clean_ws['name']
        # Pre-flight duplicate check BEFORE creating an OS window (C-6)
        if shpool_state_mod.find_workspace(host, ws_id) is not None:
            return None
        sname = shpool_state_mod.make_kitty_session_name(host, ws_id)
        session_obj, clean_ws = manifest.build_kitty_session(
            host, clean_ws, get_options(), client_id=eff_cid, session_name=sname
        )
    except (manifest.ManifestValidationError, ValueError):
        return None
    with suppress(Exception):
        from . import ctl_server
        ctl_server.ensure_host_server(boss, host)
    os_wid = boss.add_os_window(startup_session=session_obj)
    tm = boss.os_window_map.get(os_wid)
    if tm is not None:
        tabs = list(getattr(tm, 'tabs', ()))
        _tag_session_windows(tabs, sname)
        registry.register_tabs_panes(tabs, host=host, ws_id=ws_id, ws_name=ws_name)
    shpool_state_mod.register_os_window_workspace(
        os_wid,
        host=host,
        ws_id=ws_id,
        ws_name=ws_name,
        client_id=eff_cid,
        owner_host=owner_host or ohost,
        generation=int(clean_ws.get('generation') or 1),
        next_pane_seq=int(clean_ws.get('next_pane_seq') or 2),
        session_name=sname,
    )
    with suppress(Exception):
        append_to_session_history(sname)
    with suppress(Exception):
        focus_os_window(os_wid)
    if tm is not None:
        with suppress(Exception):
            tm.mark_tab_bar_dirty()
    return os_wid


def switch_to_workspace_session(
    boss: Any,
    os_wid: int,
    session_name: str,
) -> bool:
    """Instantly switch to an already-loaded Kitty native workspace session (0ms, no reconnect)."""
    from kitty.fast_data_types import focus_os_window
    from kitty.session import switch_to_session
    from . import state as shpool_state

    tm = boss.os_window_map.get(os_wid)
    # Remember the outgoing session's active tab before switching away
    if tm is not None:
        cur_tab = getattr(tm, 'active_tab', None)
        if cur_tab is not None:
            cur_sn = shpool_state.tab_session_name(cur_tab)
            if cur_sn and cur_sn != session_name:
                shpool_state.record_session_active_tab(os_wid, cur_sn, getattr(cur_tab, 'id', None))

    switched = False
    target_tab = None
    if tm is not None:
        sess_tabs = [
            t for t in getattr(tm, 'tabs', ())
            if shpool_state.tab_session_name(t) == session_name
        ]
        if sess_tabs:
            rem_tid = shpool_state.get_session_active_tab(os_wid, session_name)
            if rem_tid is not None:
                target_tab = next((t for t in sess_tabs if getattr(t, 'id', None) == rem_tid), None)
            if target_tab is None:
                hist = list(getattr(tm, 'active_tab_history', ()) or ())
                by_id = {getattr(t, 'id', None): t for t in sess_tabs}
                for h_tid in reversed(hist):
                    if h_tid in by_id:
                        target_tab = by_id[h_tid]
                        break
            if target_tab is None:
                target_tab = sess_tabs[0]

    with suppress(Exception):
        switched = bool(switch_to_session(boss, session_name))
    if target_tab is not None and tm is not None:
        with suppress(Exception):
            tm.set_active_tab(target_tab)
            switched = True
    if switched:
        with suppress(Exception):
            focus_os_window(os_wid)
        if tm is not None:
            with suppress(Exception):
                tm.mark_tab_bar_dirty()
    return switched


def open_workspace_in_os_window(
    boss: Any,
    os_wid: int,
    host: str,
    ws_data: dict[str, Any],
    shpool_state_mod: Any,
    client_id: str | None = None,
    owner_host: str | None = None,
) -> bool:
    """Load a claimed workspace as a native Kitty session inside an existing OS window.

    Existing tabs/sessions in `os_wid` remain alive in memory; with `tab_bar_filter`,
    Kitty displays only the newly focused session's tabs for instant switching.
    """
    from kitty.fast_data_types import focus_os_window, get_options
    from kitty.session import append_to_session_history

    tm = boss.os_window_map.get(os_wid)
    if tm is None:
        return open_workspace_in_new_os_window(
            boss, host, ws_data, shpool_state_mod, client_id=client_id, owner_host=owner_host
        ) is not None

    cid, ohost = get_client_identity()
    eff_cid = client_id or cid
    try:
        clean_ws = manifest.validate_manifest(ws_data)
        ws_id = clean_ws['id']
        ws_name = clean_ws['name']
        sname = shpool_state_mod.make_kitty_session_name(host, ws_id)
        session_obj, clean_ws = manifest.build_kitty_session(
            host, clean_ws, get_options(), client_id=eff_cid, session_name=sname
        )
    except (manifest.ManifestValidationError, ValueError):
        return False

    with suppress(Exception):
        from . import ctl_server
        ctl_server.ensure_host_server(boss, host)

    prev_tab_ids = {t.id for t in getattr(tm, 'tabs', ())}
    for prev_t in getattr(tm, 'tabs', ()):
        for prev_w in getattr(prev_t, 'windows', ()):
            if getattr(prev_w, 'destroyed', False):
                continue
            if not (getattr(prev_w, 'created_in_session_name', None) or '').strip():
                p_sname = shpool_state_mod.window_session_name(prev_w)
                if p_sname:
                    with suppress(Exception):
                        prev_w.created_in_session_name = p_sname
    reg_sn = shpool_state_mod.register_os_window_workspace(
        os_wid,
        host=host,
        ws_id=ws_id,
        ws_name=ws_name,
        client_id=eff_cid,
        owner_host=owner_host or ohost,
        generation=int(clean_ws.get('generation') or 1),
        next_pane_seq=int(clean_ws.get('next_pane_seq') or 2),
        detached=False,
        detaching=True,
        session_name=sname,
    )
    if not reg_sn:
        return False
    try:
        tm.add_tabs_from_session(session_obj, session_name=sname)
        new_tabs = [t for t in getattr(tm, 'tabs', ()) if t.id not in prev_tab_ids]
        _tag_session_windows(new_tabs, sname)
        registry.register_tabs_panes(new_tabs, host=host, ws_id=ws_id, ws_name=ws_name)
        if new_tabs:
            active_idx = int(clean_ws.get('active_tab_idx') or 0)
            active_idx = max(0, min(active_idx, len(new_tabs) - 1))
            with suppress(Exception):
                tm.set_active_tab(new_tabs[active_idx])
    finally:
        shpool_state_mod.set_os_window_detaching(os_wid, False, session_name=sname)
    with suppress(Exception):
        append_to_session_history(sname)
    with suppress(Exception):
        focus_os_window(os_wid)
    with suppress(Exception):
        tm.mark_tab_bar_dirty()
    return True


def detach_workspace_session(
    boss: Any,
    os_wid: int,
    session_name: str,
    shpool_state_mod: Any,
) -> bool:
    """Detach a single workspace session from `os_wid` without closing sibling sessions."""
    tm = boss.os_window_map.get(os_wid)
    meta = shpool_state_mod.get_os_window_workspace(os_wid, session_name)
    if tm is None or meta is None:
        return False
    host = meta['host']
    ws_id = meta['ws_id']
    session_tabs = [
        t for t in getattr(tm, 'tabs', ())
        if _tab_belongs_to_session(t, session_name, host, ws_id, shpool_state_mod)
    ]
    other_tabs = [t for t in getattr(tm, 'tabs', ()) if t not in session_tabs]

    shpool_state_mod.set_os_window_detaching(os_wid, True, session_name=session_name)
    if other_tabs:
        # Focus a sibling tab first so closing this session's tabs leaves a clean active tab.
        with suppress(Exception):
            tm.set_active_tab(other_tabs[-1])
    for t in session_tabs:
        with suppress(Exception):
            boss.close_tab_no_confirm(t)
    shpool_state_mod.unregister_os_window_workspace(os_wid, session_name)
    if other_tabs:
        with suppress(Exception):
            tm.mark_tab_bar_dirty()
    return True


def rebuild_workspace_in_os_window(
    boss: Any,
    os_wid: int,
    host: str,
    ws_data: dict[str, Any],
    shpool_state_mod: Any,
    client_id: str | None = None,
    owner_host: str | None = None,
) -> bool:
    """Rebuild tabs & splits for a single workspace session inside an existing Kitty OS window."""
    from kitty.fast_data_types import focus_os_window, get_options
    from kitty.session import append_to_session_history

    tm = boss.os_window_map.get(os_wid)
    if tm is None:
        return open_workspace_in_new_os_window(
            boss, host, ws_data, shpool_state_mod, client_id=client_id, owner_host=owner_host
        ) is not None

    cid, ohost = get_client_identity()
    eff_cid = client_id or cid
    try:
        clean_ws = manifest.validate_manifest(ws_data)
        ws_id = clean_ws['id']
        ws_name = clean_ws['name']
        sname = shpool_state_mod.make_kitty_session_name(host, ws_id)
        session_obj, clean_ws = manifest.build_kitty_session(
            host, clean_ws, get_options(), client_id=eff_cid, session_name=sname
        )
    except (manifest.ManifestValidationError, ValueError):
        return False

    with suppress(Exception):
        from . import ctl_server
        ctl_server.ensure_host_server(boss, host)

    old_tabs = [
        t for t in getattr(tm, 'tabs', ())
        if _tab_belongs_to_session(t, sname, host, ws_id, shpool_state_mod)
    ]

    prev_tab_ids = {t.id for t in getattr(tm, 'tabs', ())}
    reg_sn = shpool_state_mod.register_os_window_workspace(
        os_wid,
        host=host,
        ws_id=ws_id,
        ws_name=ws_name,
        client_id=eff_cid,
        owner_host=owner_host or ohost,
        generation=int(clean_ws.get('generation') or 1),
        next_pane_seq=int(clean_ws.get('next_pane_seq') or 2),
        detached=False,
        detaching=True,
        session_name=sname,
    )
    if not reg_sn:
        return False
    try:
        tm.add_tabs_from_session(session_obj, session_name=sname)
        new_tabs = [t for t in getattr(tm, 'tabs', ()) if t.id not in prev_tab_ids]
        _tag_session_windows(new_tabs, sname)
        registry.register_tabs_panes(new_tabs, host=host, ws_id=ws_id, ws_name=ws_name)
        for old_t in old_tabs:
            with suppress(Exception):
                boss.close_tab_no_confirm(old_t)
        if new_tabs:
            active_idx = int(clean_ws.get('active_tab_idx') or 0)
            active_idx = max(0, min(active_idx, len(new_tabs) - 1))
            with suppress(Exception):
                tm.set_active_tab(new_tabs[active_idx])
    finally:
        shpool_state_mod.set_os_window_detaching(os_wid, False, session_name=sname)
    with suppress(Exception):
        append_to_session_history(sname)
    with suppress(Exception):
        focus_os_window(os_wid)
    with suppress(Exception):
        tm.mark_tab_bar_dirty()
    return True


def transition_os_window_to_taken_over(
    boss: Any,
    os_wid: int,
    host: str,
    ws_id: str,
    ws_name: str,
    new_owner_host: str,
    shpool_state_mod: Any,
) -> bool:
    """Replace an evicted workspace session's tabs with the Catppuccin 'Taken over' reconnect screen."""
    from kitty.fast_data_types import get_options

    tm = boss.os_window_map.get(os_wid)
    if tm is None:
        return False
    sname = shpool_state_mod.make_kitty_session_name(host, ws_id)
    meta = shpool_state_mod.get_os_window_workspace(os_wid, sname)
    if meta and meta.get('detached'):
        return True

    # Build the programmatic reattach Session BEFORE mutating workspace state (P0-1)
    try:
        session_obj, spec = manifest.build_reattach_session(
            host=host,
            ws_id=ws_id,
            ws_name=ws_name,
            new_owner_host=new_owner_host,
            os_wid=os_wid,
            opts=get_options(),
            session_name=sname,
        )
    except (manifest.ManifestValidationError, ValueError):
        return False

    shpool_state_mod.mark_os_window_detached(os_wid, new_owner_host=spec['owner_host'], session_name=sname)
    old_tabs = [
        t for t in getattr(tm, 'tabs', ())
        if _tab_belongs_to_session(t, sname, host, ws_id, shpool_state_mod)
    ]
    prev_tab_ids = {t.id for t in getattr(tm, 'tabs', ())}
    tm.add_tabs_from_session(session_obj, session_name=sname)
    new_tabs = [t for t in getattr(tm, 'tabs', ()) if t.id not in prev_tab_ids]
    _tag_session_windows(new_tabs, sname)
    registry.register_tabs_panes(
        new_tabs,
        host=host,
        ws_id=ws_id,
        ws_name=spec['ws_name'],
        is_placeholder=True,
    )
    for old_t in old_tabs:
        with suppress(Exception):
            boss.close_tab_no_confirm(old_t)
    with suppress(Exception):
        tm.mark_tab_bar_dirty()
    return True


def reattach_workspace_in_place(
    boss: Any,
    os_wid: int,
    host: str,
    ws_id: str,
    shpool_state_mod: Any,
) -> tuple[bool, str]:
    """Async claim + rebuild of a detached workspace in `os_wid` (safe to call from main thread)."""
    from . import mainthread
    from . import plugins as mux_plugins

    if not registry.mark_attaching(host, ws_id):
        return (False, 'reattach already in progress')
    cid, ohost = get_client_identity()

    def _on_done(res: Any, exc: BaseException | None) -> None:
        registry.clear_attaching(host, ws_id)
        ws_data, err = res if (exc is None and isinstance(res, tuple)) else (None, str(exc))
        if ws_data is not None:
            ok = rebuild_workspace_in_os_window(
                boss,
                os_wid,
                host,
                ws_data,
                shpool_state_mod,
                client_id=cid,
                owner_host=ohost,
            )
            if ok:
                mux_plugins.mark_tab_bars_dirty(boss)
            else:
                mux_plugins.notify(boss, f'Reconnect failed ({host})', 'Failed to rebuild workspace session')
        elif err:
            mux_plugins.notify(boss, f'Reconnect failed ({host})', str(err))

    mainthread.run_async(
        lambda: claim_workspace(host, ws_id, client_id=cid, owner_host=ohost),
        _on_done,
        name=f'kitty-mux-ws-reattach-{ws_id}',
    )
    return (True, '')
