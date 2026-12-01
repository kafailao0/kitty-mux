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
import copy
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import time
from typing import Any

WORKSPACE_DIR_REMOTE = '$HOME/.local/state/kitty-mux/workspaces'
WORKSPACE_DIR_LOCAL = os.path.expanduser('~/.local/state/kitty-mux/workspaces')
LOCAL_HOST_ALIAS = 'local'
_PKG_DIR = os.path.dirname(os.path.realpath(__file__))
SHPOOL_SSH_SCRIPT = os.path.join(_PKG_DIR, 'ssh.py')
REATTACH_SCRIPT = os.path.join(_PKG_DIR, 'reattach.py')
PYTHON_BIN = (
    '/usr/bin/python3'
    if (sys.platform == 'darwin' and os.path.exists('/usr/bin/python3'))
    else (shutil.which('python3') or '/usr/bin/python3')
)
SSH_BIN = (
    '/usr/local/bin/ssh'
    if (sys.platform == 'darwin' and os.path.exists('/usr/local/bin/ssh'))
    else (shutil.which('ssh') or 'ssh')
)

_CLIENT_HOST = re.sub(r'[^A-Za-z0-9._-]', '', socket.gethostname().split('.', 1)[0]) or 'client'
_CLIENT_ID = f'{_CLIENT_HOST}-{os.getpid()}-{secrets.token_hex(2)}'


def is_local_host(host: str | None) -> bool:
    """Return True if `host` targets the local machine's shpool daemon directly."""
    return bool(host and host.strip().lower() == LOCAL_HOST_ALIAS)


def find_local_shpool() -> str | None:
    """Locate a local `shpool` executable if installed."""
    found = shutil.which('shpool')
    if found and os.access(found, os.X_OK):
        return found
    for cand in (
        os.path.expanduser('~/.local/bin/shpool'),
        os.path.expanduser('~/.cargo/bin/shpool'),
        '/usr/local/bin/shpool',
        '/opt/homebrew/bin/shpool',
        '/usr/bin/shpool',
    ):
        if os.path.exists(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def local_shpool_env() -> dict[str, str]:
    """Environment dict with XDG_RUNTIME_DIR ensured for local shpool calls."""
    env = dict(os.environ)
    if sys.platform.startswith('linux'):
        env.setdefault('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')
    return env


def read_local_workspace_owners() -> dict[str, dict[str, Any]]:
    """Fast local read of ~/.local/state/shpool-mux/workspaces/*.json (no subprocess)."""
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


def get_client_identity() -> tuple[str, str]:
    """Return (client_id, short_owner_host) for this Kitty process."""
    return (_CLIENT_ID, _CLIENT_HOST)


def make_workspace_id() -> str:
    return secrets.token_hex(3)


def make_pty_name(ws_id: str, seq: int) -> str:
    return f'kmux_{ws_id}_p{seq}'


def _default_single_pane_layout(pane_id: int = 1) -> dict[str, Any]:
    return {
        'pairs': {'horizontal': False, 'one': pane_id},
        'opts': {
            'split_axis': 'vertical',
            'equalize_on_window_close': 'n',
            'proportional': 'n',
        },
        'class': 'Splits',
        'all_windows': {
            'active_group_idx': 0,
            'active_group_history': [],
            'window_groups': [{'id': pane_id, 'window_ids': [pane_id]}],
        },
        'last_used_layout': 'splits:split_axis=vertical',
    }


def make_initial_workspace(
    name: str,
    client_id: str,
    owner_host: str,
    ws_id: str | None = None,
    initial_cwd: str = '',
) -> dict[str, Any]:
    wid = ws_id or make_workspace_id()
    pty = make_pty_name(wid, 1)
    return {
        'version': 1,
        'id': wid,
        'name': (name or wid).strip() or wid,
        'owner_client_id': client_id,
        'owner_host': owner_host,
        'generation': 1,
        'updated_at': time.time(),
        'next_pane_seq': 2,
        'active_tab_idx': 0,
        'tabs': [
            {
                'title': '',
                'layout_name': 'splits:split_axis=vertical',
                'layout_state': _default_single_pane_layout(1),
                'active_pane_id': 1,
                'panes': [
                    {
                        'id': 1,
                        'shpool_session': pty,
                        'cwd': initial_cwd,
                    }
                ],
            }
        ],
    }


# --- Tree & layout remapping / pruning helpers ---

def _remap_pairs(node: Any, id_map: dict[int, int]) -> Any:
    if isinstance(node, int):
        return id_map.get(node)
    if not isinstance(node, dict):
        return None
    out: dict[str, Any] = {}
    if 'horizontal' in node:
        out['horizontal'] = bool(node['horizontal'])
    if 'bias' in node:
        out['bias'] = node['bias']
    one = _remap_pairs(node.get('one'), id_map) if 'one' in node else None
    two = _remap_pairs(node.get('two'), id_map) if 'two' in node else None
    if one is not None and two is not None:
        out['one'] = one
        out['two'] = two
        return out
    if one is not None:
        return one
    if two is not None:
        return two
    return None


def _prune_pairs(node: Any, keep_ids: set[int]) -> Any:
    if isinstance(node, int):
        return node if node in keep_ids else None
    if not isinstance(node, dict):
        return None
    one = _prune_pairs(node.get('one'), keep_ids) if 'one' in node else None
    two = _prune_pairs(node.get('two'), keep_ids) if 'two' in node else None
    if one is not None and two is not None:
        res = dict(node)
        res['one'] = one
        res['two'] = two
        return res
    if one is not None:
        return one
    if two is not None:
        return two
    return None


def _normalize_pairs_root(pairs: Any, pane_ids: list[int]) -> dict[str, Any]:
    if isinstance(pairs, dict):
        return pairs
    if isinstance(pairs, int):
        return {'horizontal': False, 'one': pairs}
    first = pane_ids[0] if pane_ids else 1
    return {'horizontal': False, 'one': first}


def prune_dead_panes(ws_data: dict[str, Any], live_sessions: set[str]) -> dict[str, Any]:
    """Prune dead shpool PTYs from a workspace manifest while preserving surviving split trees.

    If the workspace has zero live PTYs on the server (e.g. brand-new or all died
    after a remote reboot), rebuild a fresh 1-tab/1-pane entry so attach still works.
    """
    ws = copy.deepcopy(ws_data)
    tabs_in = ws.get('tabs') or []
    any_live = any(
        p.get('shpool_session') in live_sessions
        for t in tabs_in
        for p in (t.get('panes') or [])
    )
    if not any_live:
        # Either freshly created (no PTYs started yet) or remote rebooted: keep all
        # saved tabs/panes and flag `_resurrecting` so allowlisted commands relaunch.
        if tabs_in and (tabs_in[0].get('panes') or []):
            ws['_resurrecting'] = True
            return ws
        seq = max(1, int(ws.get('next_pane_seq') or 1))
        ws['next_pane_seq'] = seq + 1
        ws['active_tab_idx'] = 0
        ws['tabs'] = [
            {
                'title': '',
                'layout_name': 'splits:split_axis=vertical',
                'layout_state': _default_single_pane_layout(1),
                'active_pane_id': 1,
                'panes': [{'id': 1, 'shpool_session': make_pty_name(ws['id'], seq), 'cwd': ''}],
            }
        ]
        return ws

    new_tabs: list[dict[str, Any]] = []
    old_active_tab = int(ws.get('active_tab_idx') or 0)
    new_active_tab = 0
    for tidx, tab in enumerate(tabs_in):
        panes = [p for p in (tab.get('panes') or []) if p.get('shpool_session') in live_sessions]
        if not panes:
            continue
        if tidx == old_active_tab:
            new_active_tab = len(new_tabs)
        keep_ids = {int(p['id']) for p in panes}
        pane_ids = [int(p['id']) for p in panes]
        lstate = copy.deepcopy(tab.get('layout_state') or {})
        if isinstance(lstate, dict) and lstate.get('class') == 'Splits':
            pruned = _prune_pairs(lstate.get('pairs'), keep_ids)
            lstate['pairs'] = _normalize_pairs_root(pruned, pane_ids)
            groups = [{'id': pid, 'window_ids': [pid]} for pid in pane_ids]
            active_pid = int(tab.get('active_pane_id') or pane_ids[0])
            if active_pid not in keep_ids:
                active_pid = pane_ids[0]
            active_g_idx = pane_ids.index(active_pid)
            lstate['all_windows'] = {
                'active_group_idx': active_g_idx,
                'active_group_history': [],
                'window_groups': groups,
            }
        else:
            active_pid = pane_ids[0]
            lstate = _default_single_pane_layout(active_pid)
        new_tabs.append({
            'title': tab.get('title') or '',
            'layout_name': tab.get('layout_name') or 'splits:split_axis=vertical',
            'layout_state': lstate,
            'active_pane_id': active_pid,
            'panes': panes,
        })

    if not new_tabs:
        seq = max(1, int(ws.get('next_pane_seq') or 1))
        ws['next_pane_seq'] = seq + 1
        ws['active_tab_idx'] = 0
        ws['tabs'] = [
            {
                'title': '',
                'layout_name': 'splits:split_axis=vertical',
                'layout_state': _default_single_pane_layout(1),
                'active_pane_id': 1,
                'panes': [{'id': 1, 'shpool_session': make_pty_name(ws['id'], seq), 'cwd': ''}],
            }
        ]
        return ws

    ws['tabs'] = new_tabs
    ws['active_tab_idx'] = max(0, min(new_active_tab, len(new_tabs) - 1))
    ws['_resurrecting'] = False
    return ws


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
    ssh_cmd = [SSH_BIN, '-T', '-o', 'ConnectTimeout=4']
    if batch_mode:
        ssh_cmd.extend(['-o', 'BatchMode=yes'])
    quoted_args = ' '.join(shlex.quote(a) for a in op_args)
    remote_cmd = f'python3 -c {shlex.quote(_REMOTE_PY_HELPER)} {quoted_args}'
    ssh_cmd.extend([host, remote_cmd])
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
    return (list(data.get('workspaces') or []), None)


def create_workspace(
    host: str,
    name: str,
    client_id: str | None = None,
    owner_host: str | None = None,
    initial_cwd: str = '',
) -> tuple[dict[str, Any] | None, str | None]:
    cid, ohost = get_client_identity()
    ws = make_initial_workspace(
        name=name,
        client_id=client_id or cid,
        owner_host=owner_host or ohost,
        initial_cwd=initial_cwd,
    )
    ok, data, err = _run_remote_mux(host, ['create'], stdin_payload=ws, timeout=6.0)
    if not ok:
        return (None, err or 'failed to create workspace')
    return (data.get('workspace') or ws, None)


def claim_workspace(
    host: str,
    ws_id: str,
    client_id: str | None = None,
    owner_host: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    cid, ohost = get_client_identity()
    ok, data, err = _run_remote_mux(
        host,
        ['claim', ws_id, client_id or cid, owner_host or ohost],
        timeout=6.0,
    )
    if not ok:
        return (None, err or 'failed to claim workspace')
    ws = data.get('workspace')
    if not isinstance(ws, dict):
        return (None, 'missing workspace payload')
    live_set = set(data.get('live_sessions') or ())
    pruned = prune_dead_panes(ws, live_set)
    return (pruned, None)


def save_workspace(
    host: str,
    ws_data: dict[str, Any],
    expected_client_id: str,
    timeout: float = 4.0,
) -> tuple[bool, dict[str, Any], str]:
    return _run_remote_mux(
        host,
        ['save', expected_client_id],
        stdin_payload=ws_data,
        timeout=timeout,
        batch_mode=True,
    )


def rename_workspace(host: str, ws_id: str, new_name: str) -> tuple[bool, str]:
    clean = new_name.strip()
    if not clean:
        return (False, 'workspace name cannot be empty')
    ok, _data, err = _run_remote_mux(host, ['rename', ws_id, clean], timeout=5.0)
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
        uv = getattr(w, 'user_vars', None) or {}
        if (uv.get('shpool_host') or '').strip() == host and (uv.get('shpool_ws_id') or '').strip() == ws_id:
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
        from . import config as mux_config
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
            uv = getattr(w, 'user_vars', None) or {}
            if uv.get('shpool_reattach_placeholder') == '1':
                continue
            ctx = shpool_state_mod.detect_remote_context(w)
            sess = (ctx.get('session') or uv.get('shpool_session') or '').strip()
            if not sess:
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
            if pin_icon:
                pane_obj['pin_icon'] = pin_icon
            cmd_info = cached_cmds.get(sess)
            if cmd_info and 'mux_config' in locals():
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
    return {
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
    }


def build_kitty_session_text(host: str, ws_data: dict[str, Any], client_id: str = '') -> str:
    """Build a Kitty session script that recreates all tabs, splits, and shpool PTYs."""
    ws_id = ws_data['id']
    ws_name = ws_data.get('name') or ws_id
    eff_client_id = client_id or ws_data.get('owner_client_id') or ''
    lines: list[str] = []
    tabs = ws_data.get('tabs') or []

    for tab in tabs:
        title = (tab.get('title') or '').strip()
        lines.append(f'new_tab {title}' if title else 'new_tab')
        layout_name = tab.get('layout_name') or 'splits:split_axis=vertical'
        lines.append(f'layout {layout_name}')
        lines.append('enabled_layouts splits:split_axis=vertical,stack')
        lstate = tab.get('layout_state')
        if isinstance(lstate, dict) and lstate:
            lines.append('set_layout_state ' + json.dumps(lstate, separators=(',', ':')))

        active_pid = int(tab.get('active_pane_id') or 1)
        for pane in tab.get('panes') or []:
            pid = int(pane['id'])
            sess = pane['shpool_session']
            cwd = (pane.get('cwd') or '').strip()
            unser = json.dumps({'id': pid}, separators=(',', ':'))
            parts = [
                'launch',
                shlex.quote(f'kitty-unserialize-data={unser}'),
                f'--var={shlex.quote("shpool_host=" + host)}',
                f'--var={shlex.quote("shpool_session=" + sess)}',
                f'--var={shlex.quote("shpool_ws_id=" + ws_id)}',
                f'--var={shlex.quote("shpool_ws_name=" + ws_name)}',
            ]
            if cwd:
                parts.append(f'--var={shlex.quote("remote_cwd=" + cwd)}')
            pin_icon = (pane.get('pin_icon') or '').strip()
            if pin_icon:
                parts.append(f'--var={shlex.quote("pin_icon=" + pin_icon)}')
            parts.extend([
                shlex.quote(PYTHON_BIN),
                shlex.quote(SHPOOL_SSH_SCRIPT),
                '--session',
                shlex.quote(sess),
                '--ws-id',
                shlex.quote(ws_id),
            ])
            if eff_client_id:
                parts.extend(['--client-id', shlex.quote(eff_client_id)])
            if cwd:
                parts.extend(['--dir', shlex.quote(cwd)])
            resurrect_cmd = (pane.get('cmd') or '').strip()
            prefill_cmd = (pane.get('prefill_cmd') or '').strip()
            if ws_data.get('_resurrecting'):
                if resurrect_cmd:
                    parts.extend(['--resurrect-cmd', shlex.quote(resurrect_cmd)])
                elif prefill_cmd:
                    parts.extend(['--prefill-cmd', shlex.quote(prefill_cmd)])
            parts.append(shlex.quote(host))
            lines.append(' '.join(parts))
            if pid == active_pid:
                lines.append('focus')

    active_tab_idx = int(ws_data.get('active_tab_idx') or 0)
    if tabs:
        active_tab_idx = max(0, min(active_tab_idx, len(tabs) - 1))
        lines.append(f'focus_tab {active_tab_idx}')
    return '\n'.join(lines) + '\n'


def open_workspace_in_new_os_window(
    boss: Any,
    host: str,
    ws_data: dict[str, Any],
    shpool_state_mod: Any,
    client_id: str | None = None,
    owner_host: str | None = None,
) -> int | None:
    """Open a claimed remote workspace in a new dedicated Kitty OS window (tagged as a native session)."""
    from kitty.fast_data_types import focus_os_window, get_options
    from kitty.session import append_to_session_history, parse_session

    cid, ohost = get_client_identity()
    eff_cid = client_id or cid
    ws_id = ws_data['id']
    sname = shpool_state_mod.make_kitty_session_name(host, ws_id)
    with suppress(Exception):
        from . import ctl_server
        ctl_server.ensure_host_server(boss, host)
    raw = build_kitty_session_text(host, ws_data, client_id=eff_cid)
    sessions = list(parse_session(raw, get_options()))
    if not sessions:
        return None
    with suppress(Exception):
        sessions[0].session_name = sname
    os_wid = boss.add_os_window(startup_session=sessions[0])
    tm = boss.os_window_map.get(os_wid)
    if tm is not None:
        _tag_session_windows(list(getattr(tm, 'tabs', ())), sname)
    shpool_state_mod.register_os_window_workspace(
        os_wid,
        host=host,
        ws_id=ws_id,
        ws_name=ws_data.get('name') or ws_id,
        client_id=eff_cid,
        owner_host=owner_host or ohost,
        generation=int(ws_data.get('generation') or 1),
        next_pane_seq=int(ws_data.get('next_pane_seq') or 2),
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
    from kitty.session import append_to_session_history, parse_session

    tm = boss.os_window_map.get(os_wid)
    if tm is None:
        return open_workspace_in_new_os_window(
            boss, host, ws_data, shpool_state_mod, client_id=client_id, owner_host=owner_host
        ) is not None

    cid, ohost = get_client_identity()
    eff_cid = client_id or cid
    ws_id = ws_data['id']
    sname = shpool_state_mod.make_kitty_session_name(host, ws_id)

    with suppress(Exception):
        from . import ctl_server
        ctl_server.ensure_host_server(boss, host)

    raw = build_kitty_session_text(host, ws_data, client_id=eff_cid)
    sessions = list(parse_session(raw, get_options()))
    if not sessions:
        return False
    with suppress(Exception):
        sessions[0].session_name = sname

    prev_tab_ids = {t.id for t in getattr(tm, 'tabs', ())}
    # Ensure any pre-existing workspace tabs in this OS window have their session_name tagged
    for prev_t in getattr(tm, 'tabs', ()):
        for prev_w in getattr(prev_t, 'windows', ()):
            if getattr(prev_w, 'destroyed', False):
                continue
            if not (getattr(prev_w, 'created_in_session_name', None) or '').strip():
                p_sname = shpool_state_mod.window_session_name(prev_w)
                if p_sname:
                    with suppress(Exception):
                        prev_w.created_in_session_name = p_sname
    shpool_state_mod.register_os_window_workspace(
        os_wid,
        host=host,
        ws_id=ws_id,
        ws_name=ws_data.get('name') or ws_id,
        client_id=eff_cid,
        owner_host=owner_host or ohost,
        generation=int(ws_data.get('generation') or 1),
        next_pane_seq=int(ws_data.get('next_pane_seq') or 2),
        detached=False,
        detaching=True,
        session_name=sname,
    )
    tm.add_tabs_from_session(sessions[0], session_name=sname)
    new_tabs = [t for t in getattr(tm, 'tabs', ()) if t.id not in prev_tab_ids]
    _tag_session_windows(new_tabs, sname)
    if new_tabs:
        active_idx = int(ws_data.get('active_tab_idx') or 0)
        active_idx = max(0, min(active_idx, len(new_tabs) - 1))
        with suppress(Exception):
            tm.set_active_tab(new_tabs[active_idx])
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
    from kitty.session import append_to_session_history, parse_session

    tm = boss.os_window_map.get(os_wid)
    if tm is None:
        return open_workspace_in_new_os_window(
            boss, host, ws_data, shpool_state_mod, client_id=client_id, owner_host=owner_host
        ) is not None

    cid, ohost = get_client_identity()
    eff_cid = client_id or cid
    ws_id = ws_data['id']
    sname = shpool_state_mod.make_kitty_session_name(host, ws_id)

    with suppress(Exception):
        from . import ctl_server
        ctl_server.ensure_host_server(boss, host)

    old_tabs = [
        t for t in getattr(tm, 'tabs', ())
        if _tab_belongs_to_session(t, sname, host, ws_id, shpool_state_mod)
    ]
    raw = build_kitty_session_text(host, ws_data, client_id=eff_cid)
    sessions = list(parse_session(raw, get_options()))
    if not sessions:
        return False
    with suppress(Exception):
        sessions[0].session_name = sname

    prev_tab_ids = {t.id for t in getattr(tm, 'tabs', ())}
    # Mark reattaching so closing placeholder/old tabs never triggers destructive saves
    shpool_state_mod.register_os_window_workspace(
        os_wid,
        host=host,
        ws_id=ws_id,
        ws_name=ws_data.get('name') or ws_id,
        client_id=eff_cid,
        owner_host=owner_host or ohost,
        generation=int(ws_data.get('generation') or 1),
        next_pane_seq=int(ws_data.get('next_pane_seq') or 2),
        detached=False,
        detaching=True,
        session_name=sname,
    )
    tm.add_tabs_from_session(sessions[0], session_name=sname)
    new_tabs = [t for t in getattr(tm, 'tabs', ()) if t.id not in prev_tab_ids]
    _tag_session_windows(new_tabs, sname)
    for old_t in old_tabs:
        with suppress(Exception):
            boss.close_tab_no_confirm(old_t)
    if new_tabs:
        active_idx = int(ws_data.get('active_tab_idx') or 0)
        active_idx = max(0, min(active_idx, len(new_tabs) - 1))
        with suppress(Exception):
            tm.set_active_tab(new_tabs[active_idx])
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
    from kitty.session import parse_session

    tm = boss.os_window_map.get(os_wid)
    if tm is None:
        return False
    sname = shpool_state_mod.make_kitty_session_name(host, ws_id)
    meta = shpool_state_mod.get_os_window_workspace(os_wid, sname)
    if meta and meta.get('detached'):
        return True

    shpool_state_mod.mark_os_window_detached(os_wid, new_owner_host=new_owner_host, session_name=sname)
    old_tabs = [
        t for t in getattr(tm, 'tabs', ())
        if _tab_belongs_to_session(t, sname, host, ws_id, shpool_state_mod)
    ]
    prev_tab_ids = {t.id for t in getattr(tm, 'tabs', ())}
    launch_line = ' '.join([
        'launch',
        '--var=shpool_reattach_placeholder=1',
        f'--var={shlex.quote("shpool_host=" + host)}',
        f'--var={shlex.quote("shpool_ws_id=" + ws_id)}',
        f'--var={shlex.quote("shpool_ws_name=" + ws_name)}',
        shlex.quote(PYTHON_BIN),
        shlex.quote(REATTACH_SCRIPT),
        shlex.quote(host),
        shlex.quote(ws_id),
        shlex.quote(ws_name),
        shlex.quote(new_owner_host or 'another client'),
        str(os_wid),
    ])
    raw = f'new_tab {ws_name}\n{launch_line}\nfocus\n'
    sessions = list(parse_session(raw, get_options()))
    if not sessions:
        return False
    with suppress(Exception):
        sessions[0].session_name = sname
    tm.add_tabs_from_session(sessions[0], session_name=sname)
    new_tabs = [t for t in getattr(tm, 'tabs', ()) if t.id not in prev_tab_ids]
    _tag_session_windows(new_tabs, sname)
    for old_t in old_tabs:
        with suppress(Exception):
            boss.close_tab_no_confirm(old_t)
    with suppress(Exception):
        tm.mark_tab_bar_dirty()
    return True
