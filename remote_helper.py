#!/usr/bin/env python3
"""Standalone workspace manifest helper for local and remote (SSH-piped) execution.

Stdlib-only (Python 3.9+) so it can be:
  - executed locally as a subprocess or imported directly in tests, OR
  - piped verbatim to ``ssh -- <host> python3 - <op> [args...]``.

Guarantees (P0-5 / P0-6 / D-7):
  - Exclusive ``fcntl.flock`` around every mutating op (no save-vs-claim races).
  - Tri-state ``zmx list`` result: ``delete_if_owner`` and ``prune`` fail CLOSED
    when ``zmx`` fails or times out.
  - Workspace pane membership is determined STRICTLY from manifests (never PTY
    name prefixes).
  - Atomic ``transfer_panes`` rewrites source and destination manifests under
    one lock and deletes the source manifest when its pane list becomes empty.
  - Monotonic ``rev`` check prevents out-of-order saves from clobbering newer state.
  - Total coercion on presentation fields (``generation``, ``rev``, ``name``,
    ``updated_at``) so a corrupt manifest never crashes ``list``/``claim``/``save``.
"""

from __future__ import annotations

import contextlib
import fcntl
import glob
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time

_ID_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z')
_SESS_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.@:-]{0,127}\Z')
_MAX_PANE_ID = 1_000_000
_MAX_GEN = 10 ** 12
_MAX_REV = 10 ** 12


def _ws_dir() -> str:
    override = (os.environ.get('KITTY_MUX_WORKSPACES_DIR') or '').strip()
    if override:
        d = os.path.expanduser(override)
    else:
        d = os.path.expanduser('~/.local/state/kitty-mux/workspaces')
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def _coerce_int(val, default=0, minimum=0, maximum=None):
    if isinstance(val, bool) or val is None:
        return default
    if isinstance(val, float) and not math.isfinite(val):
        return default
    try:
        n = int(val)
    except (ValueError, TypeError, OverflowError):
        return default
    if n < minimum:
        return default
    if maximum is not None and n > maximum:
        return maximum
    return n


def _coerce_float(val, default=0.0):
    if isinstance(val, bool) or val is None:
        return default
    try:
        f = float(val)
    except (ValueError, TypeError, OverflowError):
        return default
    return f if math.isfinite(f) else default


def _coerce_str(val, default=''):
    if isinstance(val, str):
        return val
    return default


def _zmx_env():
    env = dict(os.environ)
    env['ZMX_NO_DETACH_KEY'] = '1'
    if sys.platform.startswith('linux'):
        env.setdefault('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')
    return env


def find_zmx():
    env_bin = (os.environ.get('KITTY_MUX_ZMX_BIN') or '').strip()
    if env_bin and os.path.exists(env_bin) and os.access(env_bin, os.X_OK):
        return env_bin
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


def zmx_list_tristate():
    """Return ``(ok, {session_name: 'attached'|'detached'})``. Never conflates failure with empty."""
    try:
        res = subprocess.run(
            [find_zmx(), 'list'],
            capture_output=True,
            text=True,
            timeout=3,
            env=_zmx_env(),
            check=False,
        )
        if res.returncode != 0:
            return (False, {})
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
            clients = _coerce_int(kv.get('clients'), 0, minimum=0)
            out[name] = 'attached' if clients > 0 else 'detached'
        return (True, out)
    except Exception:
        return (False, {})


def atomic_write(ws_dir, path, data):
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


def ws_path(ws_dir, ws_id):
    if not isinstance(ws_id, str) or not _ID_RE.match(ws_id):
        raise ValueError('invalid workspace id')
    return os.path.join(ws_dir, f'{ws_id}.json')


@contextlib.contextmanager
def _workspaces_lock(ws_dir, *, exclusive=True):
    lock_file = os.path.join(ws_dir, '.workspaces.lock')
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _validate_identity_before_claim(d, expected_ws_id):
    if not isinstance(d, dict):
        return 'manifest must be a JSON object'
    wid = d.get('id')
    if not isinstance(wid, str) or not _ID_RE.match(wid) or wid != expected_ws_id:
        return 'invalid workspace id'
    tabs = d.get('tabs')
    if not isinstance(tabs, list) or len(tabs) > 256:
        return 'tabs must be a list (max 256)'
    non_empty_tabs = 0
    for t in tabs:
        if not isinstance(t, dict) or not isinstance(t.get('panes'), list) or len(t['panes']) > 128:
            return 'invalid tab entry'
        seen_p = set()
        for pn in t['panes']:
            if not isinstance(pn, dict):
                return 'invalid pane entry'
            pid = pn.get('id')
            ps = pn.get('shpool_session')
            if isinstance(pid, bool) or not isinstance(pid, int) or pid < 1 or pid > _MAX_PANE_ID or pid in seen_p:
                return 'invalid pane id'
            seen_p.add(pid)
            if not isinstance(ps, str) or not _SESS_RE.match(ps):
                return 'invalid pane session'
        if seen_p:
            non_empty_tabs += 1
    if non_empty_tabs == 0:
        return 'workspace has no valid panes'
    return ''


def _prune_pairs_helper(node, keep_ids):
    if isinstance(node, int) and not isinstance(node, bool):
        return node if node in keep_ids else None
    if not isinstance(node, dict):
        return None
    one = _prune_pairs_helper(node.get('one'), keep_ids) if 'one' in node else None
    two = _prune_pairs_helper(node.get('two'), keep_ids) if 'two' in node else None
    if one is not None and two is not None:
        res = dict(node)
        res['one'] = one
        res['two'] = two
        return res
    return one if one is not None else two


def _remove_sessions_from_manifest(d, remove_set):
    """Remove all panes matching ``remove_set`` from manifest ``d``; return remaining pane count."""
    old_tabs = d.get('tabs') if isinstance(d.get('tabs'), list) else []
    old_active = _coerce_int(d.get('active_tab_idx'), 0, minimum=0)
    new_tabs = []
    new_active = 0
    total_panes = 0
    for tidx, t in enumerate(old_tabs):
        if not isinstance(t, dict):
            continue
        raw_panes = t.get('panes') if isinstance(t.get('panes'), list) else []
        kept = [pn for pn in raw_panes if isinstance(pn, dict) and pn.get('shpool_session') not in remove_set]
        if not kept:
            continue
        if tidx == old_active:
            new_active = len(new_tabs)
        total_panes += len(kept)
        pane_ids = [_coerce_int(pn.get('id'), idx + 1, minimum=1, maximum=_MAX_PANE_ID) for idx, pn in enumerate(kept)]
        keep_ids = set(pane_ids)
        active_pid = _coerce_int(t.get('active_pane_id'), pane_ids[0], minimum=1)
        if active_pid not in keep_ids:
            active_pid = pane_ids[0]
        lstate = t.get('layout_state') if isinstance(t.get('layout_state'), dict) else {}
        pruned_pairs = _prune_pairs_helper(lstate.get('pairs'), keep_ids)
        if isinstance(pruned_pairs, int) and not isinstance(pruned_pairs, bool):
            pruned_pairs = {'horizontal': False, 'one': pruned_pairs}
        elif not isinstance(pruned_pairs, dict):
            pruned_pairs = {'horizontal': False, 'one': pane_ids[0]}
        new_lstate = dict(lstate)
        new_lstate['pairs'] = pruned_pairs
        new_lstate['all_windows'] = {
            'active_group_idx': pane_ids.index(active_pid),
            'active_group_history': [],
            'window_groups': [{'id': pid, 'window_ids': [pid]} for pid in pane_ids],
        }
        new_tab = dict(t)
        new_tab['panes'] = kept
        new_tab['active_pane_id'] = active_pid
        new_tab['layout_state'] = new_lstate
        new_tabs.append(new_tab)
    d['tabs'] = new_tabs
    d['active_tab_idx'] = min(new_active, max(0, len(new_tabs) - 1)) if new_tabs else 0
    return total_panes


def _detect_os_id():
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
    return os_id


def dispatch(argv, stdin_text=''):
    op = argv[1]
    ws_dir = _ws_dir()

    if op == 'list':
        zmx_ok, live = zmx_list_tristate()
        items = []
        with _workspaces_lock(ws_dir, exclusive=False):
            for p in sorted(glob.glob(os.path.join(ws_dir, '*.json'))):
                try:
                    with open(p, encoding='utf-8') as f:
                        d = json.load(f)
                    if not isinstance(d, dict):
                        continue
                    raw_tabs = d.get('tabs')
                    tabs = raw_tabs if isinstance(raw_tabs, list) else []
                    panes = [
                        pn
                        for t in tabs if isinstance(t, dict)
                        for pn in (t.get('panes') if isinstance(t.get('panes'), list) else [])
                        if isinstance(pn, dict)
                    ]
                    live_cnt = sum(1 for pn in panes if _coerce_str(pn.get('shpool_session')) in live)
                    att_cnt = sum(
                        1 for pn in panes
                        if 'attached' in live.get(_coerce_str(pn.get('shpool_session')), '').lower()
                    )
                    tabs_summary = []
                    for t_idx, t in enumerate(tabs):
                        if not isinstance(t, dict):
                            continue
                        t_panes = t.get('panes') if isinstance(t.get('panes'), list) else []
                        t_cwd = ''
                        for pn in t_panes:
                            if isinstance(pn, dict) and isinstance(pn.get('cwd'), str) and pn['cwd']:
                                t_cwd = pn['cwd']
                                break
                        tabs_summary.append({
                            'idx': t_idx,
                            'title': _coerce_str(t.get('title')).strip(),
                            'cwd': t_cwd,
                            'panes_count': len(t_panes),
                        })
                    ws_id_val = _coerce_str(d.get('id')) or os.path.splitext(os.path.basename(p))[0]
                    name_val = _coerce_str(d.get('name'))
                    items.append({
                        'id': ws_id_val,
                        'name': name_val,
                        'tabs_count': len(tabs),
                        'panes_count': len(panes),
                        'live_panes': live_cnt,
                        'attached_panes': att_cnt,
                        'owner_client_id': _coerce_str(d.get('owner_client_id')),
                        'owner_host': _coerce_str(d.get('owner_host')),
                        'generation': _coerce_int(d.get('generation'), 0, minimum=0, maximum=_MAX_GEN),
                        'rev': _coerce_int(d.get('rev'), 0, minimum=0, maximum=_MAX_REV),
                        'updated_at': _coerce_float(d.get('updated_at'), 0.0),
                        'tabs': tabs_summary,
                    })
                except Exception:
                    continue
        items.sort(key=lambda x: (-x['updated_at'], _coerce_str(x.get('name')).lower()))
        return {
            'ok': True,
            'os_id': _detect_os_id(),
            'zmx_ok': zmx_ok,
            'workspaces': items,
            'live_sessions': sorted(live.keys()),
        }

    if op == 'resolve_memberships':
        memberships = {}
        with _workspaces_lock(ws_dir, exclusive=False):
            for p in sorted(glob.glob(os.path.join(ws_dir, '*.json'))):
                try:
                    with open(p, encoding='utf-8') as f:
                        d = json.load(f)
                    if not isinstance(d, dict):
                        continue
                    wid = _coerce_str(d.get('id'))
                    if not wid or not _ID_RE.match(wid):
                        continue
                    info = {
                        'ws_id': wid,
                        'ws_name': _coerce_str(d.get('name')) or wid,
                        'owner_client_id': _coerce_str(d.get('owner_client_id')),
                        'owner_host': _coerce_str(d.get('owner_host')),
                        'generation': _coerce_int(d.get('generation'), 0, minimum=0, maximum=_MAX_GEN),
                        'rev': _coerce_int(d.get('rev'), 0, minimum=0, maximum=_MAX_REV),
                    }
                    for t in (d.get('tabs') if isinstance(d.get('tabs'), list) else []):
                        if not isinstance(t, dict):
                            continue
                        for pn in (t.get('panes') if isinstance(t.get('panes'), list) else []):
                            if isinstance(pn, dict):
                                s = _coerce_str(pn.get('shpool_session'))
                                if s and _SESS_RE.match(s):
                                    memberships[s] = info
                except Exception:
                    continue
        return {'ok': True, 'memberships': memberships}

    if op == 'create':
        payload = json.loads(stdin_text)
        with _workspaces_lock(ws_dir, exclusive=True):
            p = ws_path(ws_dir, payload['id'])
            payload['generation'] = _coerce_int(payload.get('generation'), 1, minimum=1, maximum=_MAX_GEN)
            payload['rev'] = max(1, _coerce_int(payload.get('rev'), 1, minimum=1, maximum=_MAX_REV))
            payload['updated_at'] = time.time()
            atomic_write(ws_dir, p, payload)
        return {'ok': True, 'workspace': payload}

    if op == 'claim':
        ws_id, client_id, owner_host = argv[2], argv[3], argv[4]
        with _workspaces_lock(ws_dir, exclusive=True):
            p = ws_path(ws_dir, ws_id)
            if not os.path.exists(p):
                return {'ok': False, 'error': 'not_found'}
            with open(p, encoding='utf-8') as f:
                d = json.load(f)
            err = _validate_identity_before_claim(d, ws_id)
            if err:
                return {'ok': False, 'error': 'invalid_manifest: ' + err}
            d['owner_client_id'] = client_id
            d['owner_host'] = owner_host
            d['generation'] = min(_MAX_GEN, _coerce_int(d.get('generation'), 0, minimum=0, maximum=_MAX_GEN) + 1)
            d['rev'] = min(_MAX_REV, _coerce_int(d.get('rev'), 0, minimum=0, maximum=_MAX_REV) + 1)
            d['updated_at'] = time.time()
            atomic_write(ws_dir, p, d)
        zmx_ok, live_map = zmx_list_tristate()
        return {'ok': True, 'workspace': d, 'live_sessions': sorted(live_map.keys()), 'zmx_ok': zmx_ok}

    if op == 'save':
        expected_client = argv[2]
        payload = json.loads(stdin_text)
        with _workspaces_lock(ws_dir, exclusive=True):
            p = ws_path(ws_dir, payload['id'])
            cur_rev = 0
            if os.path.exists(p):
                with open(p, encoding='utf-8') as f:
                    cur = json.load(f)
                cur_owner = _coerce_str(cur.get('owner_client_id'))
                cur_gen = _coerce_int(cur.get('generation'), 0, minimum=0, maximum=_MAX_GEN)
                cur_rev = _coerce_int(cur.get('rev'), 0, minimum=0, maximum=_MAX_REV)
                if cur_owner and expected_client and cur_owner != expected_client:
                    return {
                        'ok': False,
                        'error': 'taken_over',
                        'owner_client_id': cur_owner,
                        'owner_host': _coerce_str(cur.get('owner_host')),
                        'generation': cur_gen,
                        'rev': cur_rev,
                    }
                inc_rev = _coerce_int(payload.get('rev'), -1, minimum=0, maximum=_MAX_REV) if 'rev' in payload else -1
                if inc_rev >= 0 and inc_rev < cur_rev:
                    return {
                        'ok': False,
                        'error': 'stale_rev',
                        'rev': cur_rev,
                    }
                cur_name = _coerce_str(cur.get('name'))
                if cur_name and not payload.get('_force_name'):
                    payload['name'] = cur_name
                payload['generation'] = max(cur_gen, _coerce_int(payload.get('generation'), 0, minimum=0, maximum=_MAX_GEN))
                payload['rev'] = min(_MAX_REV, max(cur_rev, inc_rev if inc_rev >= 0 else cur_rev) + 1)
            else:
                payload['generation'] = _coerce_int(payload.get('generation'), 1, minimum=1, maximum=_MAX_GEN)
                payload['rev'] = min(_MAX_REV, _coerce_int(payload.get('rev'), 0, minimum=0, maximum=_MAX_REV) + 1)
            payload.pop('_force_name', None)
            payload['updated_at'] = time.time()
            atomic_write(ws_dir, p, payload)
        return {'ok': True, 'name': _coerce_str(payload.get('name')), 'rev': payload['rev']}

    if op == 'transfer_panes':
        req = json.loads(stdin_text)
        src_ws_id = _coerce_str(req.get('src_ws_id'))
        dst_ws_id = _coerce_str(req.get('dst_ws_id'))
        client_id = _coerce_str(req.get('client_id'))
        raw_sessions = req.get('sessions') if isinstance(req.get('sessions'), list) else []
        sessions = {s for s in raw_sessions if isinstance(s, str) and _SESS_RE.match(s)}
        dst_payload = req.get('dst_payload') if isinstance(req.get('dst_payload'), dict) else None
        if not src_ws_id or not sessions:
            return {'ok': False, 'error': 'missing src_ws_id or sessions'}
        with _workspaces_lock(ws_dir, exclusive=True):
            src_p = ws_path(ws_dir, src_ws_id)
            src_deleted = False
            src_rev = 0
            dst_rev = 0
            if os.path.exists(src_p):
                with open(src_p, encoding='utf-8') as f:
                    src_d = json.load(f)
                src_owner = _coerce_str(src_d.get('owner_client_id'))
                if src_owner and client_id and src_owner != client_id:
                    return {
                        'ok': False,
                        'error': 'taken_over',
                        'ws_id': src_ws_id,
                        'owner_client_id': src_owner,
                        'owner_host': _coerce_str(src_d.get('owner_host')),
                    }
            else:
                src_d = None

            if dst_ws_id:
                dst_p = ws_path(ws_dir, dst_ws_id)
                cur_dst = None
                if os.path.exists(dst_p):
                    with open(dst_p, encoding='utf-8') as f:
                        cur_dst = json.load(f)
                    dst_owner = _coerce_str(cur_dst.get('owner_client_id'))
                    if dst_owner and client_id and dst_owner != client_id:
                        return {
                            'ok': False,
                            'error': 'taken_over',
                            'ws_id': dst_ws_id,
                            'owner_client_id': dst_owner,
                            'owner_host': _coerce_str(cur_dst.get('owner_host')),
                        }
                if dst_payload is not None and dst_payload.get('id') == dst_ws_id:
                    cur_dst_gen = _coerce_int(cur_dst.get('generation'), 0, minimum=0, maximum=_MAX_GEN) if isinstance(cur_dst, dict) else 0
                    cur_dst_rev = _coerce_int(cur_dst.get('rev'), 0, minimum=0, maximum=_MAX_REV) if isinstance(cur_dst, dict) else 0
                    cur_dst_name = _coerce_str(cur_dst.get('name')) if isinstance(cur_dst, dict) else ''
                    if cur_dst_name and not dst_payload.get('_force_name'):
                        dst_payload['name'] = cur_dst_name
                    dst_payload.pop('_force_name', None)
                    dst_payload['generation'] = max(cur_dst_gen, _coerce_int(dst_payload.get('generation'), 1, minimum=1, maximum=_MAX_GEN))
                    dst_rev = min(_MAX_REV, max(cur_dst_rev, _coerce_int(dst_payload.get('rev'), 0, minimum=0, maximum=_MAX_REV)) + 1)
                    dst_payload['rev'] = dst_rev
                    dst_payload['updated_at'] = time.time()
                    atomic_write(ws_dir, dst_p, dst_payload)

            if src_d is not None:
                rem = _remove_sessions_from_manifest(src_d, sessions)
                if rem == 0:
                    try:
                        os.unlink(src_p)
                    except OSError:
                        pass
                    src_deleted = True
                else:
                    src_rev = min(_MAX_REV, _coerce_int(src_d.get('rev'), 0, minimum=0, maximum=_MAX_REV) + 1)
                    src_d['rev'] = src_rev
                    src_d['updated_at'] = time.time()
                    atomic_write(ws_dir, src_p, src_d)

        return {'ok': True, 'src_deleted': src_deleted, 'src_rev': src_rev, 'dst_rev': dst_rev}

    if op == 'kill_panes':
        req = json.loads(stdin_text)
        ws_id = _coerce_str(req.get('ws_id'))
        client_id = _coerce_str(req.get('client_id'))
        raw_sessions = req.get('sessions') if isinstance(req.get('sessions'), list) else []
        sessions = [s for s in raw_sessions if isinstance(s, str) and _SESS_RE.match(s)]
        if not sessions:
            return {'ok': True, 'killed': []}
        with _workspaces_lock(ws_dir, exclusive=True):
            if ws_id:
                p = ws_path(ws_dir, ws_id)
                if os.path.exists(p):
                    with open(p, encoding='utf-8') as f:
                        cur = json.load(f)
                    cur_owner = _coerce_str(cur.get('owner_client_id'))
                    if cur_owner and client_id and cur_owner != client_id:
                        return {
                            'ok': False,
                            'error': 'taken_over',
                            'owner_client_id': cur_owner,
                            'owner_host': _coerce_str(cur.get('owner_host')),
                        }
            subprocess.run(
                [find_zmx(), 'kill', '--force', *sessions],
                capture_output=True,
                text=True,
                timeout=4,
                env=_zmx_env(),
                check=False,
            )
        return {'ok': True, 'killed': sessions}

    if op == 'rename':
        ws_id, new_name = argv[2], argv[3]
        with _workspaces_lock(ws_dir, exclusive=True):
            p = ws_path(ws_dir, ws_id)
            if not os.path.exists(p):
                return {'ok': False, 'error': 'not_found'}
            with open(p, encoding='utf-8') as f:
                d = json.load(f)
            d['name'] = new_name
            d['rev'] = min(_MAX_REV, _coerce_int(d.get('rev'), 0, minimum=0, maximum=_MAX_REV) + 1)
            d['updated_at'] = time.time()
            atomic_write(ws_dir, p, d)
        return {'ok': True, 'workspace': d}

    if op == 'kill':
        ws_id = argv[2]
        sessions = []
        with _workspaces_lock(ws_dir, exclusive=True):
            p = ws_path(ws_dir, ws_id)
            if os.path.exists(p):
                with open(p, encoding='utf-8') as f:
                    d = json.load(f)
                for t in (d.get('tabs') if isinstance(d.get('tabs'), list) else []):
                    if not isinstance(t, dict):
                        continue
                    for pn in (t.get('panes') if isinstance(t.get('panes'), list) else []):
                        if isinstance(pn, dict):
                            s = _coerce_str(pn.get('shpool_session'))
                            if s and _SESS_RE.match(s) and s not in sessions:
                                sessions.append(s)
                try:
                    os.unlink(p)
                except OSError:
                    pass
        if sessions:
            subprocess.run(
                [find_zmx(), 'kill', '--force', *sessions],
                capture_output=True,
                text=True,
                timeout=4,
                env=_zmx_env(),
                check=False,
            )
        return {'ok': True, 'killed': sessions}

    if op == 'prune':
        zmx_ok, live_map = zmx_list_tristate()
        if not zmx_ok:
            return {'ok': False, 'pruned': [], 'error': 'zmx_unavailable'}
        referenced = set()
        with _workspaces_lock(ws_dir, exclusive=False):
            for p in glob.glob(os.path.join(ws_dir, '*.json')):
                try:
                    with open(p, encoding='utf-8') as f:
                        d = json.load(f)
                    for t in (d.get('tabs') if isinstance(d.get('tabs'), list) else []):
                        if not isinstance(t, dict):
                            continue
                        for pn in (t.get('panes') if isinstance(t.get('panes'), list) else []):
                            if isinstance(pn, dict):
                                s = _coerce_str(pn.get('shpool_session'))
                                if s:
                                    referenced.add(s)
                except Exception:
                    continue
        orphans = sorted(s for s in live_map.keys() if s.startswith('kmux_') and s not in referenced)
        if orphans:
            subprocess.run(
                [find_zmx(), 'kill', '--force', *orphans],
                capture_output=True,
                text=True,
                timeout=4,
                env=_zmx_env(),
                check=False,
            )
        return {'ok': True, 'pruned': orphans}

    if op == 'delete_if_owner':
        ws_id, expected_client = argv[2], argv[3]
        with _workspaces_lock(ws_dir, exclusive=True):
            p = ws_path(ws_dir, ws_id)
            if not os.path.exists(p):
                return {'ok': True, 'deleted': False}
            with open(p, encoding='utf-8') as f:
                cur = json.load(f)
            cur_owner = _coerce_str(cur.get('owner_client_id'))
            if cur_owner and expected_client and cur_owner != expected_client:
                return {
                    'ok': False,
                    'error': 'taken_over',
                    'owner_client_id': cur_owner,
                    'owner_host': _coerce_str(cur.get('owner_host')),
                }
            zmx_ok, live_map = zmx_list_tristate()
            if not zmx_ok:
                # Fail CLOSED: never delete a workspace manifest when zmx list failed (P0-6)
                return {'ok': False, 'deleted': False, 'error': 'zmx_unavailable'}
            # Membership strictly from manifest panes, NEVER PTY-name prefix (P0-5)
            live_for_ws = []
            for t in (cur.get('tabs') if isinstance(cur.get('tabs'), list) else []):
                if not isinstance(t, dict):
                    continue
                for pn in (t.get('panes') if isinstance(t.get('panes'), list) else []):
                    if isinstance(pn, dict):
                        s = _coerce_str(pn.get('shpool_session'))
                        if s and s in live_map:
                            live_for_ws.append(s)
            if live_for_ws:
                return {'ok': True, 'deleted': False, 'reason': 'live_sessions', 'live_count': len(live_for_ws)}
            try:
                os.unlink(p)
            except OSError:
                pass
            return {'ok': True, 'deleted': True}

    if op == 'owner':
        ws_id = argv[2]
        with _workspaces_lock(ws_dir, exclusive=False):
            p = ws_path(ws_dir, ws_id)
            if not os.path.exists(p):
                return {'ok': True, 'exists': False}
            with open(p, encoding='utf-8') as f:
                cur = json.load(f)
        return {
            'ok': True,
            'exists': True,
            'name': _coerce_str(cur.get('name')),
            'owner_client_id': _coerce_str(cur.get('owner_client_id')),
            'owner_host': _coerce_str(cur.get('owner_host')),
            'generation': _coerce_int(cur.get('generation'), 0, minimum=0, maximum=_MAX_GEN),
            'rev': _coerce_int(cur.get('rev'), 0, minimum=0, maximum=_MAX_REV),
        }

    return {'ok': False, 'error': f'unknown op {op!r}'}


def main(argv=None):
    args = sys.argv if argv is None else argv
    stdin_text = sys.stdin.read() if not sys.stdin.isatty() and args[1] in ('create', 'save', 'transfer_panes', 'kill_panes') else ''
    result = dispatch(args, stdin_text=stdin_text)
    print(json.dumps(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
