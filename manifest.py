"""Pure workspace manifest validation, layout manipulation, and safe Kitty session text builders.

Security model (P0-1):
  - Remote workspace JSON manifests come over SSH from remote hosts and MUST be
    treated as untrusted input.
  - `validate_manifest()` validates the entire schema, enforces strict allowlists
    on IDs/sessions/layouts, verifies integer types (rejecting bools), and rejects
    all C0/C1 control characters (including `\\n`, `\\r`, `\\x00`).
  - `build_kitty_session_text()` and `build_reattach_session_text()` ONLY accept
    validated values, preventing session-directive injection into `parse_session()`.
"""

from __future__ import annotations

import copy
import json
import os
import re
import secrets
import shlex
import shutil
import sys
import time
from typing import Any, Callable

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

WS_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$')
LAYOUT_NAME_RE = re.compile(
    r'^(splits(:[a-z_]+=[a-z0-9_]+)*|stack|tall|fat|grid|horizontal|vertical)$'
)


class ManifestValidationError(ValueError):
    """Raised when a workspace manifest fails schema or safety validation."""


def has_control_chars(text: str) -> bool:
    """Return True if `text` contains any C0 (0x00-0x1F) or DEL/C1 (0x7F-0x9F) char."""
    return any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in text)


def _check_safe_str(value: Any, field: str, *, max_len: int = 256, required: bool = False) -> str:
    if value is None:
        if required:
            raise ManifestValidationError(f'{field} is required')
        return ''
    if not isinstance(value, str):
        raise ManifestValidationError(f'{field} must be a string')
    if len(value) > max_len:
        raise ManifestValidationError(f'{field} exceeds max length {max_len}')
    if has_control_chars(value):
        raise ManifestValidationError(f'{field} contains forbidden control characters')
    return value


def _check_int(value: Any, field: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ManifestValidationError(f'{field} must be an integer')
    if minimum is not None and value < minimum:
        raise ManifestValidationError(f'{field} must be >= {minimum}')
    return value


def validate_ws_id(ws_id: Any) -> str:
    s = _check_safe_str(ws_id, 'id', max_len=64, required=True).strip()
    if not WS_ID_RE.match(s):
        raise ManifestValidationError(f'invalid workspace id: {s!r}')
    return s


def validate_layout_name(layout_name: Any) -> str:
    if layout_name is None or layout_name == '':
        return 'splits:split_axis=vertical'
    s = _check_safe_str(layout_name, 'layout_name', max_len=128).strip()
    if not s:
        return 'splits:split_axis=vertical'
    if not LAYOUT_NAME_RE.match(s):
        raise ManifestValidationError(f'disallowed layout_name: {s!r}')
    return s


def _validate_pairs(node: Any, depth: int = 0) -> None:
    if depth > 64:
        raise ManifestValidationError('layout_state.pairs exceeds max nesting depth')
    if node is None:
        return
    if isinstance(node, bool):
        raise ManifestValidationError('layout_state.pairs leaf cannot be bool')
    if isinstance(node, int):
        if node < 1:
            raise ManifestValidationError('layout_state.pairs leaf must be >= 1')
        return
    if not isinstance(node, dict):
        raise ManifestValidationError('layout_state.pairs node must be dict or int')
    if 'horizontal' in node and not isinstance(node['horizontal'], bool):
        raise ManifestValidationError('layout_state.pairs.horizontal must be bool')
    if 'bias' in node:
        b = node['bias']
        if isinstance(b, bool) or not isinstance(b, (int, float)) or not (0.0 < float(b) < 1.0):
            raise ManifestValidationError('layout_state.pairs.bias must be float in (0, 1)')
    if 'one' in node:
        _validate_pairs(node['one'], depth + 1)
    if 'two' in node:
        _validate_pairs(node['two'], depth + 1)


def _validate_layout_state(lstate: Any) -> dict[str, Any] | None:
    if lstate is None:
        return None
    if not isinstance(lstate, dict):
        raise ManifestValidationError('layout_state must be a dict')
    if 'pairs' in lstate:
        _validate_pairs(lstate['pairs'])
    # Ensure JSON serialization is bounded and safe
    raw = json.dumps(lstate, ensure_ascii=True, separators=(',', ':'))
    if len(raw) > 65536:
        raise ManifestValidationError('layout_state exceeds size limit')
    return lstate


def validate_manifest(ws_data: Any) -> dict[str, Any]:
    """Validate an untrusted workspace manifest dict and return a normalized copy.

    Raises `ManifestValidationError` on any invalid field, disallowed layout,
    non-integer pane id, invalid session name, or embedded control character.
    """
    if not isinstance(ws_data, dict):
        raise ManifestValidationError('manifest must be a JSON object')

    ws_id = validate_ws_id(ws_data.get('id'))
    name = _check_safe_str(ws_data.get('name', ws_id), 'name', max_len=128).strip() or ws_id
    owner_client_id = _check_safe_str(ws_data.get('owner_client_id', ''), 'owner_client_id', max_len=128)
    owner_host = _check_safe_str(ws_data.get('owner_host', ''), 'owner_host', max_len=128)
    version = _check_int(ws_data.get('version', 1), 'version', minimum=1)
    generation = _check_int(ws_data.get('generation', 1), 'generation', minimum=0)
    next_pane_seq = _check_int(ws_data.get('next_pane_seq', 2), 'next_pane_seq', minimum=1)
    active_tab_idx = _check_int(ws_data.get('active_tab_idx', 0), 'active_tab_idx', minimum=0)

    raw_tabs = ws_data.get('tabs')
    if not isinstance(raw_tabs, list):
        raise ManifestValidationError('tabs must be a list')
    if len(raw_tabs) > 256:
        raise ManifestValidationError('tabs exceeds max count')

    tabs_out: list[dict[str, Any]] = []
    for tidx, tab in enumerate(raw_tabs):
        if not isinstance(tab, dict):
            raise ManifestValidationError(f'tabs[{tidx}] must be an object')
        title = _check_safe_str(tab.get('title', ''), f'tabs[{tidx}].title', max_len=256).strip()
        layout_name = validate_layout_name(tab.get('layout_name'))
        lstate = _validate_layout_state(tab.get('layout_state'))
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
            pid = _check_int(pane.get('id'), f'tabs[{tidx}].panes[{pidx}].id', minimum=1)
            if pid in seen_pids:
                raise ManifestValidationError(f'tabs[{tidx}] duplicate pane id {pid}')
            seen_pids.add(pid)
            try:
                sess = zmx.validate_session_name(pane.get('shpool_session'))
            except ValueError as err:
                raise ManifestValidationError(f'tabs[{tidx}].panes[{pidx}].shpool_session: {err}') from err
            cwd = _check_safe_str(pane.get('cwd', ''), f'tabs[{tidx}].panes[{pidx}].cwd', max_len=4096).strip()
            pane_clean: dict[str, Any] = {
                'id': pid,
                'shpool_session': sess,
                'cwd': cwd,
            }
            if 'pin_icon' in pane and pane.get('pin_icon'):
                pane_clean['pin_icon'] = _check_safe_str(
                    pane.get('pin_icon'), f'tabs[{tidx}].panes[{pidx}].pin_icon', max_len=32
                ).strip()
            if 'cmd' in pane and pane.get('cmd'):
                pane_clean['cmd'] = _check_safe_str(
                    pane.get('cmd'), f'tabs[{tidx}].panes[{pidx}].cmd', max_len=1024
                ).strip()
            if 'prefill_cmd' in pane and pane.get('prefill_cmd'):
                pane_clean['prefill_cmd'] = _check_safe_str(
                    pane.get('prefill_cmd'), f'tabs[{tidx}].panes[{pidx}].prefill_cmd', max_len=1024
                ).strip()
            panes_out.append(pane_clean)

        active_pane_id = _check_int(tab.get('active_pane_id', 1), f'tabs[{tidx}].active_pane_id', minimum=1)
        tab_clean: dict[str, Any] = {
            'title': title,
            'layout_name': layout_name,
            'layout_state': copy.deepcopy(lstate) if lstate is not None else default_single_pane_layout(active_pane_id),
            'active_pane_id': active_pane_id,
            'panes': panes_out,
        }
        tabs_out.append(tab_clean)

    out: dict[str, Any] = {
        'version': version,
        'id': ws_id,
        'name': name,
        'owner_client_id': owner_client_id,
        'owner_host': owner_host,
        'generation': generation,
        'updated_at': float(ws_data.get('updated_at') or 0.0) if not isinstance(ws_data.get('updated_at'), bool) else 0.0,
        'next_pane_seq': next_pane_seq,
        'active_tab_idx': active_tab_idx,
        'tabs': tabs_out,
    }
    if 'rev' in ws_data and not isinstance(ws_data.get('rev'), bool) and isinstance(ws_data.get('rev'), int):
        out['rev'] = ws_data['rev']
    if ws_data.get('_resurrecting'):
        out['_resurrecting'] = True
    return out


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
                'cwd': initial_cwd,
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
    clean_name = ''.join(ch for ch in (name or wid).strip() if not has_control_chars(ch)) or wid
    clean_cwd = '' if has_control_chars(initial_cwd or '') else (initial_cwd or '').strip()
    return {
        'version': 1,
        'id': wid,
        'name': clean_name[:128],
        'owner_client_id': client_id,
        'owner_host': owner_host,
        'generation': 1,
        'updated_at': time.time(),
        'next_pane_seq': 2,
        'active_tab_idx': 0,
        'tabs': [make_default_tab(wid, 1, initial_cwd=clean_cwd)],
    }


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


# --- Safe Kitty session text builders ---

def _assert_single_line(line: str, context: str) -> str:
    if '\n' in line or '\r' in line or '\x00' in line:
        raise ManifestValidationError(f'unsafe newline/NUL in generated session line ({context})')
    return line


def build_kitty_session_text(
    host: str,
    ws_data: dict[str, Any],
    client_id: str = '',
    *,
    nonce_factory: Callable[[str], str] | None = None,
) -> str:
    """Validate `host` + `ws_data` and build an injection-proof Kitty session script."""
    valid_host = ssh_util.LOCAL_HOST_ALIAS if ssh_util.is_local_host(host) else ssh_util.validate_host(host)
    clean_ws = validate_manifest(ws_data)
    ws_id = clean_ws['id']
    ws_name = clean_ws['name']
    eff_client_id = _check_safe_str(
        client_id or clean_ws.get('owner_client_id') or '',
        'client_id',
        max_len=128,
    )

    lines: list[str] = []
    tabs = clean_ws['tabs']

    for tab in tabs:
        title = tab['title']
        lines.append(_assert_single_line(f'new_tab {title}' if title else 'new_tab', 'new_tab'))
        layout_name = tab['layout_name']
        lines.append(_assert_single_line(f'layout {layout_name}', 'layout'))
        lines.append('enabled_layouts splits:split_axis=vertical,stack')
        lstate = tab.get('layout_state')
        if isinstance(lstate, dict) and lstate:
            lstate_json = json.dumps(lstate, ensure_ascii=True, separators=(',', ':'))
            lines.append(_assert_single_line('set_layout_state ' + lstate_json, 'set_layout_state'))

        active_pid = tab['active_pane_id']
        for pane in tab['panes']:
            pid = pane['id']
            sess = pane['shpool_session']
            cwd = pane['cwd']
            unser = json.dumps({'id': pid}, ensure_ascii=True, separators=(',', ':'))
            parts = [
                'launch',
                shlex.quote(f'kitty-unserialize-data={unser}'),
                f'--var={shlex.quote("shpool_host=" + valid_host)}',
                f'--var={shlex.quote("shpool_session=" + sess)}',
                f'--var={shlex.quote("shpool_ws_id=" + ws_id)}',
                f'--var={shlex.quote("shpool_ws_name=" + ws_name)}',
            ]
            if nonce_factory is not None:
                nonce = nonce_factory(sess)
                if nonce:
                    parts.append(f'--env={shlex.quote("KMUX_CTL_NONCE=" + nonce)}')
            if cwd:
                parts.append(f'--var={shlex.quote("remote_cwd=" + cwd)}')
            pin_icon = pane.get('pin_icon') or ''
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
            if clean_ws.get('_resurrecting'):
                resurrect_cmd = pane.get('cmd') or ''
                prefill_cmd = pane.get('prefill_cmd') or ''
                if resurrect_cmd:
                    parts.extend(['--resurrect-cmd', shlex.quote(resurrect_cmd)])
                elif prefill_cmd:
                    parts.extend(['--prefill-cmd', shlex.quote(prefill_cmd)])
            parts.append('--')
            parts.append(shlex.quote(valid_host))
            lines.append(_assert_single_line(' '.join(parts), 'launch'))
            if pid == active_pid:
                lines.append('focus')

    if tabs:
        active_tab_idx = max(0, min(clean_ws['active_tab_idx'], len(tabs) - 1))
        lines.append(f'focus_tab {active_tab_idx}')
    return '\n'.join(lines) + '\n'


def build_reattach_session_text(
    host: str,
    ws_id: str,
    ws_name: str,
    new_owner_host: str,
    os_wid: int,
    *,
    nonce: str = '',
) -> str:
    """Build a safe Kitty session script for the 'Taken over' placeholder tab."""
    valid_host = ssh_util.LOCAL_HOST_ALIAS if ssh_util.is_local_host(host) else ssh_util.validate_host(host)
    valid_ws_id = validate_ws_id(ws_id)
    # Strip any control chars from display strings so transition never crashes on a remote string
    clean_ws_name = ''.join(ch for ch in (ws_name or valid_ws_id) if not has_control_chars(ch)).strip() or valid_ws_id
    clean_owner = ''.join(ch for ch in (new_owner_host or 'another client') if not has_control_chars(ch)).strip() or 'another client'

    parts = [
        'launch',
        '--var=shpool_reattach_placeholder=1',
        f'--var={shlex.quote("shpool_host=" + valid_host)}',
        f'--var={shlex.quote("shpool_ws_id=" + valid_ws_id)}',
        f'--var={shlex.quote("shpool_ws_name=" + clean_ws_name)}',
    ]
    if nonce:
        parts.append(f'--env={shlex.quote("KMUX_CTL_NONCE=" + nonce)}')
    parts.extend([
        shlex.quote(PYTHON_BIN),
        shlex.quote(REATTACH_SCRIPT),
        shlex.quote(valid_host),
        shlex.quote(valid_ws_id),
        shlex.quote(clean_ws_name),
        shlex.quote(clean_owner),
        str(int(os_wid)),
    ])
    lines = [
        _assert_single_line(f'new_tab {clean_ws_name}', 'reattach.new_tab'),
        _assert_single_line(' '.join(parts), 'reattach.launch'),
        'focus',
    ]
    return '\n'.join(lines) + '\n'
