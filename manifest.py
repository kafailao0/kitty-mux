"""Pure workspace manifest validation, layout manipulation, and programmatic Kitty Session builders.

Security model (P0-1 / B1-1):
  - Remote workspace JSON manifests come over SSH from remote hosts and MUST be
    treated as untrusted input.
  - Two-class validation (`validate_manifest`):
      * **Identity fields** (`id`, `shpool_session`, `pane.id`, list structure):
        strictly validated and REJECTED (`ManifestValidationError`) on violation.
      * **Presentation fields** (`name`, `title`, `layout_name`, `layout_state`,
        `cwd`, `pin_icon`, `cmd`, `prefill_cmd`, `owner_host`, `owner_client_id`,
        `active_tab_idx`, `active_pane_id`): sanitized/defaulted safely so benign
        live data (long titles, tabs in commands, Kitty layout options) NEVER
        bricks a workspace while all control/line-break characters (including
        U+2028/U+2029) are stripped.
  - `build_kitty_session()` and `build_reattach_session()` construct
    `kitty.session.Session` programmatically using `list[str]` argv (never
    `parse_session` text!), completely eliminating `splitlines()` injection AND
    Kitty's `$VAR` environment expansion/exfiltration.
  - `build_managed_pane_launch_args()` is the single shared argv builder used by
    workspace restore, `kitten.py`, and `ctl_server.py`.
"""

from __future__ import annotations

import copy
import json
import os
import re
import secrets
import shutil
import sys
import time
from typing import Any

from . import ssh_util
from . import zmx

_PKG_DIR = os.path.dirname(os.path.realpath(__file__))
SHPOOL_SSH_SCRIPT = os.path.join(_PKG_DIR, 'ssh.py')
REATTACH_SCRIPT = os.path.join(_PKG_DIR, 'reattach.py')
PYTHON_BIN = (
    '/usr/bin/python3'
    if (sys.platform == 'darwin' and os.path.exists('/usr/bin/python3'))
    else (shutil.which('python3') or '/usr/bin/python3')
)

WS_ID_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}')
# Allows standard Kitty layouts with optional Kitty layout options (e.g. `tall:bias=50;full_size=1`)
LAYOUT_NAME_RE = re.compile(
    r'(splits|stack|tall|fat|grid|horizontal|vertical)(:[A-Za-z0-9_;=-]{1,96})?'
)
_ALLOWED_SPLITS_OPTS = frozenset(('split_axis', 'equalize_on_window_close', 'proportional'))


class ManifestValidationError(ValueError):
    """Raised when a workspace manifest fails identity/schema validation."""


def has_control_chars(text: str) -> bool:
    """Return True if `text` contains any C0, DEL/C1, or Unicode line/paragraph separator."""
    if not text:
        return False
    for ch in text:
        o = ord(ch)
        if o < 0x20 or (0x7F <= o <= 0x9F) or ch in ('\u2028', '\u2029'):
            return True
    # Defensive check: match Python's str.splitlines() separator set exactly
    return len(('a' + text + 'a').splitlines()) > 1


def sanitize_display_str(value: Any, *, max_len: int = 256, default: str = '', replace_tabs: bool = True) -> str:
    """Sanitize a presentation string: remove control/line-break chars and clamp length."""
    if not isinstance(value, str):
        return default
    s = value.replace('\t', ' ') if replace_tabs else value
    cleaned = ''.join(
        ch for ch in s
        if not (ord(ch) < 0x20 or (0x7F <= ord(ch) <= 0x9F) or ch in ('\u2028', '\u2029'))
    )
    cleaned = cleaned.strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len]
    return cleaned or default


def sanitize_cwd(value: Any) -> str:
    """Sanitize a pane working directory (must start with `/` or `~`, no control chars)."""
    s = sanitize_display_str(value, max_len=4096, default='', replace_tabs=False)
    if not s or not (s.startswith('/') or s.startswith('~')):
        return ''
    return s


def _coerce_int(value: Any, default: int, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        n = int(value)
    except (ValueError, TypeError):
        return default
    return n if n >= minimum else default


def _require_int(value: Any, field: str, *, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ManifestValidationError(f'{field} must be an integer')
    if value < minimum:
        raise ManifestValidationError(f'{field} must be >= {minimum}')
    return value


def validate_ws_id(ws_id: Any) -> str:
    if not isinstance(ws_id, str) or has_control_chars(ws_id):
        raise ManifestValidationError(f'invalid workspace id: {ws_id!r}')
    s = ws_id.strip()
    if not s or WS_ID_RE.fullmatch(s) is None:
        raise ManifestValidationError(f'invalid workspace id: {s!r}')
    return s


def sanitize_layout_name(layout_name: Any) -> str:
    s = sanitize_display_str(layout_name, max_len=128, default='')
    if not s:
        return 'splits:split_axis=vertical'
    if LAYOUT_NAME_RE.fullmatch(s) is None:
        return 'splits:split_axis=vertical'
    return s


def _sanitize_pairs(node: Any, valid_ids: set[int], depth: int = 0) -> Any:
    if depth > 64 or node is None or isinstance(node, bool):
        return None
    if isinstance(node, int):
        return node if node in valid_ids else None
    if not isinstance(node, dict):
        return None
    one = _sanitize_pairs(node.get('one'), valid_ids, depth + 1) if 'one' in node else None
    two = _sanitize_pairs(node.get('two'), valid_ids, depth + 1) if 'two' in node else None
    if one is not None and two is not None:
        out: dict[str, Any] = {
            'horizontal': bool(node.get('horizontal', False)),
            'one': one,
            'two': two,
        }
        b = node.get('bias')
        if not isinstance(b, bool) and isinstance(b, (int, float)):
            bf = float(b)
            if 0.05 <= bf <= 0.95:
                out['bias'] = bf
        return out
    return one if one is not None else two


def _rebuild_layout_state(raw_lstate: Any, pane_ids: list[int], active_pid: int) -> dict[str, Any]:
    """Rebuild a clean, minimal Kitty Splits layout_state dict strictly from validated pane ids."""
    valid_ids = set(pane_ids)
    eff_active = active_pid if active_pid in valid_ids else (pane_ids[0] if pane_ids else 1)
    if not isinstance(raw_lstate, dict):
        return default_single_pane_layout(eff_active)

    sanitized_pairs = _sanitize_pairs(raw_lstate.get('pairs'), valid_ids)
    pairs = normalize_pairs_root(sanitized_pairs, pane_ids)

    raw_opts = raw_lstate.get('opts')
    clean_opts: dict[str, Any] = {
        'split_axis': 'vertical',
        'equalize_on_window_close': 'n',
        'proportional': 'n',
    }
    if isinstance(raw_opts, dict):
        for k in _ALLOWED_SPLITS_OPTS:
            v = raw_opts.get(k)
            if isinstance(v, str) and not has_control_chars(v) and len(v) <= 32:
                clean_opts[k] = v

    groups = [{'id': pid, 'window_ids': [pid]} for pid in pane_ids] if pane_ids else [{'id': 1, 'window_ids': [1]}]
    active_g_idx = pane_ids.index(eff_active) if eff_active in pane_ids else 0
    return {
        'pairs': pairs,
        'opts': clean_opts,
        'class': 'Splits',
        'all_windows': {
            'active_group_idx': active_g_idx,
            'active_group_history': [],
            'window_groups': groups,
        },
        'last_used_layout': 'splits:split_axis=vertical',
    }


def validate_manifest(ws_data: Any) -> dict[str, Any]:
    """Validate identity fields and sanitize presentation fields of a workspace manifest.

    Raises `ManifestValidationError` ONLY for invalid identity/structural fields
    (non-dict, invalid `id`, invalid `shpool_session`, non-int/duplicate `pane.id`).
    Presentation fields are sanitized safely so live workspaces are never bricked.
    """
    if not isinstance(ws_data, dict):
        raise ManifestValidationError('manifest must be a JSON object')

    ws_id = validate_ws_id(ws_data.get('id'))
    name = sanitize_display_str(ws_data.get('name'), max_len=128, default=ws_id)
    owner_client_id = sanitize_display_str(ws_data.get('owner_client_id'), max_len=128, default='')
    owner_host = sanitize_display_str(ws_data.get('owner_host'), max_len=128, default='')
    version = _coerce_int(ws_data.get('version'), 1, minimum=1)
    generation = _coerce_int(ws_data.get('generation'), 1, minimum=0)
    next_pane_seq = _coerce_int(ws_data.get('next_pane_seq'), 2, minimum=1)

    raw_tabs = ws_data.get('tabs')
    if not isinstance(raw_tabs, list):
        raise ManifestValidationError('tabs must be a list')
    if len(raw_tabs) > 256:
        raise ManifestValidationError('tabs exceeds max count')

    tabs_out: list[dict[str, Any]] = []
    for tidx, tab in enumerate(raw_tabs):
        if not isinstance(tab, dict):
            raise ManifestValidationError(f'tabs[{tidx}] must be an object')
        title = sanitize_display_str(tab.get('title'), max_len=256, default='')
        layout_name = sanitize_layout_name(tab.get('layout_name'))
        raw_panes = tab.get('panes')
        if not isinstance(raw_panes, list):
            raise ManifestValidationError(f'tabs[{tidx}].panes must be a list')
        if len(raw_panes) > 128:
            raise ManifestValidationError(f'tabs[{tidx}].panes exceeds max count')

        seen_pids: set[int] = set()
        panes_out: list[dict[str, Any]] = []
        for pidx, pane in enumerate(raw_panes):
            if not isinstance(pane, dict):
                raise ManifestValidationError(f'tabs[{tidx}].panes[{pidx}] must be an object')
            pid = _require_int(pane.get('id'), f'tabs[{tidx}].panes[{pidx}].id', minimum=1)
            if pid in seen_pids:
                raise ManifestValidationError(f'tabs[{tidx}] duplicate pane id {pid}')
            seen_pids.add(pid)
            raw_sess = pane.get('shpool_session')
            if not isinstance(raw_sess, str) or has_control_chars(raw_sess):
                raise ManifestValidationError(f'tabs[{tidx}].panes[{pidx}].shpool_session invalid')
            try:
                sess = zmx.validate_session_name(raw_sess)
            except ValueError as err:
                raise ManifestValidationError(f'tabs[{tidx}].panes[{pidx}].shpool_session: {err}') from err

            pane_clean: dict[str, Any] = {
                'id': pid,
                'shpool_session': sess,
                'cwd': sanitize_cwd(pane.get('cwd')),
            }
            pin_icon = sanitize_display_str(pane.get('pin_icon'), max_len=32, default='')
            if pin_icon:
                pane_clean['pin_icon'] = pin_icon
            cmd = sanitize_display_str(pane.get('cmd'), max_len=1024, default='')
            if cmd:
                pane_clean['cmd'] = cmd
            prefill_cmd = sanitize_display_str(pane.get('prefill_cmd'), max_len=1024, default='')
            if prefill_cmd:
                pane_clean['prefill_cmd'] = prefill_cmd
            panes_out.append(pane_clean)

        pane_ids = [p['id'] for p in panes_out]
        default_pid = pane_ids[0] if pane_ids else 1
        active_pid = _coerce_int(tab.get('active_pane_id'), default_pid, minimum=1)
        if pane_ids and active_pid not in seen_pids:
            active_pid = default_pid
        lstate = _rebuild_layout_state(tab.get('layout_state'), pane_ids, active_pid)

        tabs_out.append({
            'title': title,
            'layout_name': layout_name,
            'layout_state': lstate,
            'active_pane_id': active_pid,
            'panes': panes_out,
        })

    active_tab_idx = _coerce_int(ws_data.get('active_tab_idx'), 0, minimum=0)
    if tabs_out:
        active_tab_idx = min(active_tab_idx, len(tabs_out) - 1)

    updated_at_raw = ws_data.get('updated_at')
    updated_at = 0.0
    if not isinstance(updated_at_raw, bool) and isinstance(updated_at_raw, (int, float)):
        updated_at = float(updated_at_raw)

    out: dict[str, Any] = {
        'version': version,
        'id': ws_id,
        'name': name,
        'owner_client_id': owner_client_id,
        'owner_host': owner_host,
        'generation': generation,
        'updated_at': updated_at,
        'next_pane_seq': next_pane_seq,
        'active_tab_idx': active_tab_idx,
        'tabs': tabs_out,
    }
    if 'rev' in ws_data and not isinstance(ws_data.get('rev'), bool) and isinstance(ws_data.get('rev'), int):
        out['rev'] = ws_data['rev']
    if ws_data.get('_resurrecting'):
        out['_resurrecting'] = True
    return out


def sanitize_workspace_list_row(item: Any) -> dict[str, Any] | None:
    """Validate/sanitize a summary row returned by `list_workspaces` (prevents TUI escape injection)."""
    if not isinstance(item, dict):
        return None
    try:
        ws_id = validate_ws_id(item.get('id'))
    except ManifestValidationError:
        return None
    clean_tabs: list[dict[str, Any]] = []
    for t in (item.get('tabs') or []):
        if not isinstance(t, dict):
            continue
        clean_tabs.append({
            'title': sanitize_display_str(t.get('title'), max_len=256, default=''),
            'cwd': sanitize_cwd(t.get('cwd')),
            'panes': _coerce_int(t.get('panes'), 0, minimum=0),
        })
    return {
        'id': ws_id,
        'name': sanitize_display_str(item.get('name'), max_len=128, default=ws_id),
        'owner_client_id': sanitize_display_str(item.get('owner_client_id'), max_len=128, default=''),
        'owner_host': sanitize_display_str(item.get('owner_host'), max_len=128, default=''),
        'generation': _coerce_int(item.get('generation'), 0, minimum=0),
        'updated_at': float(item.get('updated_at') or 0.0) if not isinstance(item.get('updated_at'), bool) else 0.0,
        'tabs_count': _coerce_int(item.get('tabs_count'), len(clean_tabs), minimum=0),
        'panes_count': _coerce_int(item.get('panes_count'), 0, minimum=0),
        'live_panes': _coerce_int(item.get('live_panes'), 0, minimum=0),
        'attached_panes': _coerce_int(item.get('attached_panes'), 0, minimum=0),
        'tabs': clean_tabs,
    }


# --- Manifest construction & layout helpers ---

def make_workspace_id() -> str:
    return secrets.token_hex(3)


def default_single_pane_layout(pane_id: int = 1) -> dict[str, Any]:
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


def make_default_tab(ws_id: str, seq: int, *, initial_cwd: str = '') -> dict[str, Any]:
    return {
        'title': '',
        'layout_name': 'splits:split_axis=vertical',
        'layout_state': default_single_pane_layout(1),
        'active_pane_id': 1,
        'panes': [
            {
                'id': 1,
                'shpool_session': zmx.make_pty_name(ws_id, seq),
                'cwd': sanitize_cwd(initial_cwd),
            }
        ],
    }


def make_initial_workspace(
    name: str,
    client_id: str,
    owner_host: str,
    ws_id: str | None = None,
    initial_cwd: str = '',
) -> dict[str, Any]:
    wid = validate_ws_id(ws_id) if ws_id else make_workspace_id()
    return validate_manifest({
        'version': 1,
        'id': wid,
        'name': sanitize_display_str(name, max_len=128, default=wid),
        'owner_client_id': client_id,
        'owner_host': owner_host,
        'generation': 1,
        'updated_at': time.time(),
        'next_pane_seq': 2,
        'active_tab_idx': 0,
        'tabs': [make_default_tab(wid, 1, initial_cwd=initial_cwd)],
    })


def remap_pairs(node: Any, id_map: dict[int, int]) -> Any:
    if isinstance(node, int) and not isinstance(node, bool):
        return id_map.get(node)
    if not isinstance(node, dict):
        return None
    out: dict[str, Any] = {}
    if 'horizontal' in node:
        out['horizontal'] = bool(node['horizontal'])
    if 'bias' in node:
        out['bias'] = node['bias']
    one = remap_pairs(node.get('one'), id_map) if 'one' in node else None
    two = remap_pairs(node.get('two'), id_map) if 'two' in node else None
    if one is not None and two is not None:
        out['one'] = one
        out['two'] = two
        return out
    if one is not None:
        return one
    if two is not None:
        return two
    return None


def prune_pairs(node: Any, keep_ids: set[int]) -> Any:
    if isinstance(node, int) and not isinstance(node, bool):
        return node if node in keep_ids else None
    if not isinstance(node, dict):
        return None
    one = prune_pairs(node.get('one'), keep_ids) if 'one' in node else None
    two = prune_pairs(node.get('two'), keep_ids) if 'two' in node else None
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


def normalize_pairs_root(pairs: Any, pane_ids: list[int]) -> dict[str, Any]:
    if isinstance(pairs, dict):
        return pairs
    if isinstance(pairs, int) and not isinstance(pairs, bool):
        return {'horizontal': False, 'one': pairs}
    first = pane_ids[0] if pane_ids else 1
    return {'horizontal': False, 'one': first}


def prune_dead_panes(ws_data: dict[str, Any], live_sessions: set[str]) -> dict[str, Any]:
    """Prune dead zmx PTYs from a workspace manifest while preserving surviving split trees."""
    ws = copy.deepcopy(ws_data)
    tabs_in = ws.get('tabs') or []
    any_live = any(
        p.get('shpool_session') in live_sessions
        for t in tabs_in
        for p in (t.get('panes') or [])
    )
    if not any_live:
        if tabs_in and (tabs_in[0].get('panes') or []):
            ws['_resurrecting'] = True
            return ws
        seq = max(1, int(ws.get('next_pane_seq') or 1))
        ws['next_pane_seq'] = seq + 1
        ws['active_tab_idx'] = 0
        ws['tabs'] = [make_default_tab(ws['id'], seq)]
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
            pruned = prune_pairs(lstate.get('pairs'), keep_ids)
            lstate['pairs'] = normalize_pairs_root(pruned, pane_ids)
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
            lstate = default_single_pane_layout(active_pid)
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
        ws['tabs'] = [make_default_tab(ws['id'], seq)]
        return ws

    ws['tabs'] = new_tabs
    ws['active_tab_idx'] = max(0, min(new_active_tab, len(new_tabs) - 1))
    ws['_resurrecting'] = False
    return ws


# --- Single shared managed-pane launch argv builder (B1-3) ---

def build_managed_pane_launch_args(
    host: str,
    session: str,
    *,
    cwd: str = '',
    ws_id: str = '',
    ws_name: str = '',
    client_id: str = '',
    pin_icon: str = '',
    resurrect_cmd: str = '',
    prefill_cmd: str = '',
    serialized_id: int | None = None,
    launch_type: str | None = None,
    location: str | None = None,
    add_to_session: str | None = None,
    extra_opts: list[str] | None = None,
) -> list[str]:
    """Build Kitty `launch` / `Session.add_window` argv list for a managed `ssh.py` pane.

    Uses `list[str]` (no shell quoting, no `expandvars`), `--dir=<cwd>` (requires
    leading `/` or `~`), and `--` before the validated host.
    """
    valid_host = ssh_util.LOCAL_HOST_ALIAS if ssh_util.is_local_host(host) else ssh_util.validate_host(host)
    valid_sess = zmx.validate_session_name(session)
    valid_ws_id = validate_ws_id(ws_id) if ws_id else ''
    clean_ws_name = sanitize_display_str(ws_name, max_len=128, default=valid_ws_id) if valid_ws_id else ''
    clean_cwd = sanitize_cwd(cwd)
    clean_pin = sanitize_display_str(pin_icon, max_len=32, default='')
    clean_cid = sanitize_display_str(client_id, max_len=128, default='')
    clean_resurrect = sanitize_display_str(resurrect_cmd, max_len=1024, default='')
    clean_prefill = sanitize_display_str(prefill_cmd, max_len=1024, default='')

    argv: list[str] = []
    if serialized_id is not None:
        unser = json.dumps({'id': int(serialized_id)}, ensure_ascii=True, separators=(',', ':'))
        argv.append(f'kitty-unserialize-data={unser}')
    if launch_type:
        argv.append(f'--type={launch_type}')
    if location:
        argv.append(f'--location={location}')
    if add_to_session:
        argv.append(f'--add-to-session={add_to_session}')
    if extra_opts:
        argv.extend(extra_opts)

    argv.append(f'--var=shpool_host={valid_host}')
    argv.append(f'--var=shpool_session={valid_sess}')
    if valid_ws_id:
        argv.append(f'--var=shpool_ws_id={valid_ws_id}')
        argv.append(f'--var=shpool_ws_name={clean_ws_name}')
    if clean_cwd:
        argv.append(f'--var=remote_cwd={clean_cwd}')
    if clean_pin:
        argv.append(f'--var=pin_icon={clean_pin}')

    # Program & arguments (list argv -> Kitty skips shlex & expandvars)
    argv.extend([PYTHON_BIN, SHPOOL_SSH_SCRIPT, '--session', valid_sess])
    if valid_ws_id:
        argv.extend(['--ws-id', valid_ws_id])
    if clean_cid:
        argv.extend(['--client-id', clean_cid])
    if clean_cwd:
        argv.append(f'--dir={clean_cwd}')
    if clean_resurrect:
        argv.extend(['--resurrect-cmd', clean_resurrect])
    elif clean_prefill:
        argv.extend(['--prefill-cmd', clean_prefill])
    argv.extend(['--', valid_host])
    return argv


# --- Programmatic Kitty Session builders (ZERO text parsing, ZERO env expansion) ---

def build_kitty_session_spec(
    host: str,
    ws_data: dict[str, Any],
    client_id: str = '',
) -> dict[str, Any]:
    """Validate `host` + `ws_data` and return a structured, injection-proof session spec."""
    valid_host = ssh_util.LOCAL_HOST_ALIAS if ssh_util.is_local_host(host) else ssh_util.validate_host(host)
    clean_ws = validate_manifest(ws_data)
    ws_id = clean_ws['id']
    ws_name = clean_ws['name']
    eff_client_id = sanitize_display_str(client_id or clean_ws.get('owner_client_id') or '', max_len=128, default='')
    resurrecting = bool(clean_ws.get('_resurrecting'))

    tabs_spec: list[dict[str, Any]] = []
    for tab in clean_ws['tabs']:
        lstate = tab.get('layout_state')
        lstate_json = json.dumps(lstate, ensure_ascii=True, separators=(',', ':')) if isinstance(lstate, dict) and lstate else ''
        active_pid = tab['active_pane_id']
        windows_spec: list[dict[str, Any]] = []
        for pane in tab['panes']:
            pid = pane['id']
            argv = build_managed_pane_launch_args(
                valid_host,
                pane['shpool_session'],
                cwd=pane.get('cwd') or '',
                ws_id=ws_id,
                ws_name=ws_name,
                client_id=eff_client_id,
                pin_icon=pane.get('pin_icon') or '',
                resurrect_cmd=(pane.get('cmd') or '') if resurrecting else '',
                prefill_cmd=(pane.get('prefill_cmd') or '') if (resurrecting and not pane.get('cmd')) else '',
                serialized_id=pid,
            )
            windows_spec.append({
                'id': pid,
                'session': pane['shpool_session'],
                'argv': argv,
                'focus': pid == active_pid,
            })
        tabs_spec.append({
            'title': tab['title'],
            'layout_name': tab['layout_name'],
            'enabled_layouts': 'splits:split_axis=vertical,stack',
            'layout_state_json': lstate_json,
            'windows': windows_spec,
        })

    active_tab_idx = clean_ws['active_tab_idx'] if tabs_spec else 0
    return {
        'host': valid_host,
        'ws': clean_ws,
        'tabs': tabs_spec,
        'active_tab_idx': active_tab_idx,
    }


def build_kitty_session(
    host: str,
    ws_data: dict[str, Any],
    opts: Any,
    *,
    client_id: str = '',
    session_name: str = '',
) -> tuple[Any, dict[str, Any]]:
    """Build a `kitty.session.Session` object programmatically (no text parsing or `$VAR` expansion)."""
    from kitty.session import Session

    spec = build_kitty_session_spec(host, ws_data, client_id=client_id)
    sess = Session()
    if session_name:
        sess.session_name = session_name
    for tspec in spec['tabs']:
        sess.add_tab(opts, tspec['title'])
        sess.set_enabled_layouts(tspec['enabled_layouts'])
        sess.set_layout(tspec['layout_name'])
        if tspec['layout_state_json']:
            sess.set_layout_state(tspec['layout_state_json'])
        for wspec in tspec['windows']:
            sess.add_window(list(wspec['argv']))
            if wspec['focus']:
                sess.focus()
    if spec['tabs']:
        sess.focus_tab(str(spec['active_tab_idx']))
    return (sess, spec['ws'])


def build_reattach_session_spec(
    host: str,
    ws_id: str,
    ws_name: str,
    new_owner_host: str,
    os_wid: int,
) -> dict[str, Any]:
    """Return a structured, injection-proof spec for the 'Taken over' placeholder tab."""
    valid_host = ssh_util.LOCAL_HOST_ALIAS if ssh_util.is_local_host(host) else ssh_util.validate_host(host)
    valid_ws_id = validate_ws_id(ws_id)
    clean_ws_name = sanitize_display_str(ws_name, max_len=128, default=valid_ws_id)
    clean_owner = sanitize_display_str(new_owner_host, max_len=128, default='another client')
    argv = [
        '--var=shpool_reattach_placeholder=1',
        f'--var=shpool_host={valid_host}',
        f'--var=shpool_ws_id={valid_ws_id}',
        f'--var=shpool_ws_name={clean_ws_name}',
        PYTHON_BIN,
        REATTACH_SCRIPT,
        valid_host,
        valid_ws_id,
        clean_ws_name,
        clean_owner,
        str(int(os_wid)),
    ]
    return {
        'host': valid_host,
        'ws_id': valid_ws_id,
        'ws_name': clean_ws_name,
        'owner_host': clean_owner,
        'argv': argv,
    }


def build_reattach_session(
    host: str,
    ws_id: str,
    ws_name: str,
    new_owner_host: str,
    os_wid: int,
    opts: Any,
    *,
    session_name: str = '',
) -> tuple[Any, dict[str, Any]]:
    """Build a programmatic `kitty.session.Session` for the 'Taken over' placeholder tab."""
    from kitty.session import Session

    spec = build_reattach_session_spec(host, ws_id, ws_name, new_owner_host, os_wid)
    sess = Session()
    if session_name:
        sess.session_name = session_name
    sess.add_tab(opts, spec['ws_name'])
    sess.add_window(list(spec['argv']))
    sess.focus()
    return (sess, spec)
