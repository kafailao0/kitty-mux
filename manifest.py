"""Pure workspace manifest validation, layout manipulation, and programmatic Kitty Session builders.

Security model (P0-1 / B1-1 / C-4 / C-5):
  - Two-class validation (`validate_manifest`):
      * Identity fields (`id`, `shpool_session`, `pane.id`, >=1 non-empty tab):
        strictly validated and REJECTED (`ManifestValidationError`) on violation.
      * Presentation fields: TOTAL sanitizers (never raise on Infinity/NaN/wrong
        types/lone surrogates/long strings).
  - Programmatic `kitty.session.Session` builder using `list[str]` argv and
    single-token `--opt=<val>` arguments eliminates `splitlines()` injection,
    `$VAR` expansion, AND Kitty's `@selection`/`@first-line-on-screen` argv
    substitution!
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import secrets
import shutil
import sys
import time
from typing import Any

from . import config as mux_config
from . import remote_context
from . import ssh_util
from . import zmx

_MAX_PANE_ID = 1_000_000
_MAX_PANE_SEQ = 1_000_000
_MAX_GENERATION = 10 ** 12
_MAX_REV = 10 ** 12
MAX_EXEC_CMD_LEN = 16384

_PKG_DIR = os.path.dirname(os.path.realpath(__file__))
SHPOOL_SSH_SCRIPT = os.path.join(_PKG_DIR, 'ssh.py')
MUX_ATTACH_SCRIPT = os.path.join(_PKG_DIR, 'mux_attach.py')
REATTACH_SCRIPT = os.path.join(_PKG_DIR, 'reattach.py')
PYTHON_BIN = (
    '/usr/bin/python3'
    if (sys.platform == 'darwin' and os.path.exists('/usr/bin/python3'))
    else (shutil.which('python3') or '/usr/bin/python3')
)

WS_ID_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}')
AUX_ROLE_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}')
LAYOUT_NAME_RE = re.compile(
    r'(splits|stack|tall|fat|grid|horizontal|vertical)(:[A-Za-z0-9_;=-]{1,96})?'
)
_ALLOWED_SPLITS_OPTS = frozenset(('split_axis', 'equalize_on_window_close', 'proportional'))


class ManifestValidationError(ValueError):
    """Raised when a workspace manifest fails identity/schema validation."""


def has_control_chars(text: str) -> bool:
    """Return True if `text` contains C0, DEL/C1, lone surrogates, or Unicode line separators."""
    if not text:
        return False
    for ch in text:
        o = ord(ch)
        if o < 0x20 or (0x7F <= o <= 0x9F) or (0xD800 <= o <= 0xDFFF) or ch in ('\u2028', '\u2029'):
            return True
    return len(('a' + text + 'a').splitlines()) > 1


def sanitize_display_str(value: Any, *, max_len: int = 256, default: str = '', replace_tabs: bool = True) -> str:
    """Total sanitizer: strip control chars, line breaks, and lone surrogates; clamp length."""
    if not isinstance(value, str):
        return default
    s = value.replace('\t', ' ') if replace_tabs else value
    cleaned = ''.join(
        ch for ch in s
        if not (
            ord(ch) < 0x20
            or (0x7F <= ord(ch) <= 0x9F)
            or (0xD800 <= ord(ch) <= 0xDFFF)
            or ch in ('\u2028', '\u2029')
        )
    )
    cleaned = cleaned.strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len]
    return cleaned or default


def sanitize_cwd(value: Any) -> str:
    """Single rejecting CWD sanitizer (delegates to ``remote_context.sanitize_cwd``)."""
    return remote_context.sanitize_cwd(value) or ''


def _coerce_int(
    value: Any,
    default: int,
    *,
    minimum: int = 0,
    maximum: int | None = None,
) -> int:
    """Total int coercion with optional upper clamp (never raises on inf/nan/str/list/dict)."""
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, float) and not math.isfinite(value):
        return default
    try:
        n = int(value)
    except (ValueError, TypeError, OverflowError):
        return default
    if n < minimum:
        return default
    if maximum is not None and n > maximum:
        return maximum
    return n


def _coerce_float(value: Any, default: float = 0.0) -> float:
    """Total float coercion (never raises on inf/nan/str/list/dict)."""
    if isinstance(value, bool) or value is None:
        return default
    try:
        f = float(value)
    except (ValueError, TypeError, OverflowError):
        return default
    return f if math.isfinite(f) else default


def _require_int(
    value: Any,
    field: str,
    *,
    minimum: int = 1,
    maximum: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ManifestValidationError(f'{field} must be an integer')
    if value < minimum:
        raise ManifestValidationError(f'{field} must be >= {minimum}')
    if maximum is not None and value > maximum:
        raise ManifestValidationError(f'{field} must be <= {maximum}')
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
    if not s or LAYOUT_NAME_RE.fullmatch(s) is None:
        return 'splits:split_axis=vertical'
    return s


def sanitize_aux_role(value: Any) -> str:
    s = sanitize_display_str(value, max_len=64, default='')
    if not s or AUX_ROLE_RE.fullmatch(s) is None:
        return ''
    return s


def _sanitize_pairs(node: Any, valid_ids: set[int], seen_leaves: set[int], depth: int = 0) -> Any:
    if depth > 64 or node is None or isinstance(node, bool):
        return None
    if isinstance(node, int):
        if node in valid_ids and node not in seen_leaves:
            seen_leaves.add(node)
            return node
        return None
    if not isinstance(node, dict):
        return None
    one = _sanitize_pairs(node.get('one'), valid_ids, seen_leaves, depth + 1) if 'one' in node else None
    two = _sanitize_pairs(node.get('two'), valid_ids, seen_leaves, depth + 1) if 'two' in node else None
    if one is not None and two is not None:
        out: dict[str, Any] = {
            'horizontal': bool(node.get('horizontal', False)),
            'one': one,
            'two': two,
        }
        bf = _coerce_float(node.get('bias'), -1.0)
        if 0.05 <= bf <= 0.95:
            out['bias'] = bf
        return out
    return one if one is not None else two


def _build_chained_pairs(pane_ids: list[int]) -> dict[str, Any]:
    if not pane_ids:
        return {'horizontal': False, 'one': 1}
    if len(pane_ids) == 1:
        return {'horizontal': False, 'one': pane_ids[0]}
    node: dict[str, Any] = {'horizontal': False, 'one': pane_ids[0], 'two': pane_ids[1]}
    for pid in pane_ids[2:]:
        node = {'horizontal': False, 'one': node, 'two': pid}
    return node


def _rebuild_splits_state(
    raw_splits: Any,
    pane_ids: list[int],
    active_pid: int,
    *,
    splits_layout_name: str = 'splits:split_axis=vertical',
) -> dict[str, Any]:
    valid_ids = set(pane_ids)
    eff_active = active_pid if active_pid in valid_ids else (pane_ids[0] if pane_ids else 1)
    src = raw_splits if isinstance(raw_splits, dict) else {}

    seen_leaves: set[int] = set()
    sanitized_pairs = _sanitize_pairs(src.get('pairs'), valid_ids, seen_leaves)
    # E-7c: Ensure pairs tree covers ALL pane_ids so Kitty's Splits.set_layout_state never rejects it
    if sanitized_pairs is None:
        pairs = _build_chained_pairs(pane_ids)
    else:
        missing = [pid for pid in pane_ids if pid not in seen_leaves]
        if missing:
            cur: Any = sanitized_pairs
            for pid in missing:
                cur = {'horizontal': False, 'one': cur, 'two': pid}
            pairs = normalize_pairs_root(cur, pane_ids)
        else:
            pairs = normalize_pairs_root(sanitized_pairs, pane_ids)

    raw_opts = src.get('opts')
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
        'last_used_layout': splits_layout_name,
    }


def _rebuild_layout_state(
    raw_lstate: Any,
    pane_ids: list[int],
    active_pid: int,
    layout_name: str = 'splits:split_axis=vertical',
) -> dict[str, Any]:
    """Rebuild a clean, idempotent Kitty layout_state strictly from validated pane ids (E-7).

    When ``layout_name == 'stack'`` (zoomed tab), emits top-level ``class: 'Stack'``
    so Kitty's ``Stack.unserialize`` accepts it, and stores the Splits layout under
    ``other_layouts`` with ``last_used_layout`` pointing to it.
    """
    if layout_name.split(':', 1)[0] == 'stack':
        splits_key = 'splits:split_axis=vertical'
        splits_src: Any = raw_lstate
        if isinstance(raw_lstate, dict) and isinstance(raw_lstate.get('other_layouts'), dict):
            for oname, ostate in raw_lstate['other_layouts'].items():
                if not isinstance(oname, str):
                    continue
                sanitized_name = sanitize_layout_name(oname)
                if sanitized_name.split(':', 1)[0] == 'splits':
                    splits_key = sanitized_name
                    splits_src = ostate
                    break
        elif isinstance(raw_lstate, dict) and isinstance(raw_lstate.get('last_used_layout'), str):
            cand_lul = sanitize_layout_name(raw_lstate['last_used_layout'])
            if cand_lul.split(':', 1)[0] == 'splits':
                splits_key = cand_lul
        splits_state = _rebuild_splits_state(splits_src, pane_ids, active_pid, splits_layout_name=splits_key)
        return {
            'class': 'Stack',
            'all_windows': splits_state['all_windows'],
            'pairs': splits_state['pairs'],
            'other_layouts': {splits_key: splits_state},
            'last_used_layout': splits_key,
        }

    splits_name = layout_name if layout_name.split(':', 1)[0] == 'splits' else 'splits:split_axis=vertical'
    return _rebuild_splits_state(raw_lstate, pane_ids, active_pid, splits_layout_name=splits_name)


def validate_manifest(ws_data: Any) -> dict[str, Any]:
    """Validate identity fields and totally sanitize presentation fields of a workspace manifest.

    Drops pane-less tabs and guarantees >=1 valid tab/pane (raises
    `ManifestValidationError` if none survive).
    """
    if not isinstance(ws_data, dict):
        raise ManifestValidationError('manifest must be a JSON object')

    ws_id = validate_ws_id(ws_data.get('id'))
    name = sanitize_display_str(ws_data.get('name'), max_len=128, default=ws_id)
    owner_client_id = sanitize_display_str(ws_data.get('owner_client_id'), max_len=128, default='')
    owner_host = sanitize_display_str(ws_data.get('owner_host'), max_len=128, default='')
    version = _coerce_int(ws_data.get('version'), 1, minimum=1, maximum=100)
    generation = _coerce_int(ws_data.get('generation'), 1, minimum=0, maximum=_MAX_GENERATION)
    next_pane_seq = _coerce_int(ws_data.get('next_pane_seq'), 2, minimum=1, maximum=_MAX_PANE_SEQ)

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
            pid = _require_int(
                pane.get('id'),
                f'tabs[{tidx}].panes[{pidx}].id',
                minimum=1,
                maximum=_MAX_PANE_ID,
            )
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
            if pane.get('notify_suppress') is True:
                pane_clean['notify_suppress'] = True
            if pane.get('notify_always') is True:
                pane_clean['notify_always'] = True
            nprio = sanitize_display_str(pane.get('notify_priority'), max_len=16, default='').lower()
            if nprio in ('low', 'normal', 'high', 'none'):
                pane_clean['notify_priority'] = nprio
            if pane.get('aux') is True:
                pane_clean['aux'] = True
            aux_role = sanitize_aux_role(pane.get('aux_role'))
            if aux_role:
                pane_clean['aux_role'] = aux_role
            pane_title = sanitize_display_str(pane.get('title'), max_len=128, default='')
            if pane_title:
                pane_clean['title'] = pane_title
            exec_cmd = sanitize_display_str(pane.get('exec_cmd'), max_len=MAX_EXEC_CMD_LEN, default='')
            if exec_cmd:
                pane_clean['exec_cmd'] = exec_cmd
            cmd = sanitize_display_str(pane.get('cmd'), max_len=1024, default='')
            if cmd and not exec_cmd:
                pane_clean['cmd'] = cmd
            prefill_cmd = sanitize_display_str(pane.get('prefill_cmd'), max_len=1024, default='')
            if prefill_cmd and not exec_cmd:
                pane_clean['prefill_cmd'] = prefill_cmd
            panes_out.append(pane_clean)

        # Drop pane-less tabs so Kitty Session never receives a 0-window tab (C-5)
        if not panes_out:
            continue

        pane_ids = [p['id'] for p in panes_out]
        default_pid = pane_ids[0]
        active_pid = _coerce_int(tab.get('active_pane_id'), default_pid, minimum=1)
        if active_pid not in seen_pids:
            active_pid = default_pid
        lstate = _rebuild_layout_state(tab.get('layout_state'), pane_ids, active_pid, layout_name=layout_name)

        tabs_out.append({
            'title': title,
            'layout_name': layout_name,
            'layout_state': lstate,
            'active_pane_id': active_pid,
            'panes': panes_out,
        })

    if not tabs_out:
        raise ManifestValidationError('manifest has no valid tabs with panes')

    active_tab_idx = min(_coerce_int(ws_data.get('active_tab_idx'), 0, minimum=0), len(tabs_out) - 1)
    updated_at = _coerce_float(ws_data.get('updated_at'), 0.0)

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
    if 'rev' in ws_data:
        out['rev'] = _coerce_int(ws_data.get('rev'), 0, minimum=0, maximum=_MAX_REV)
    if ws_data.get('_resurrecting'):
        out['_resurrecting'] = True
    return out


def sanitize_workspace_list_row(item: Any) -> dict[str, Any] | None:
    """Total sanitizer for summary rows returned by `list_workspaces` (matches helper schema)."""
    if not isinstance(item, dict):
        return None
    try:
        ws_id = validate_ws_id(item.get('id'))
    except ManifestValidationError:
        return None
    clean_tabs: list[dict[str, Any]] = []
    raw_tabs = item.get('tabs')
    if isinstance(raw_tabs, list):
        for idx, t in enumerate(raw_tabs[:256]):
            if not isinstance(t, dict):
                continue
            p_cnt = _coerce_int(t.get('panes_count', t.get('panes')), 1, minimum=0)
            clean_tabs.append({
                'idx': _coerce_int(t.get('idx'), idx, minimum=0),
                'title': sanitize_display_str(t.get('title'), max_len=256, default=''),
                'cwd': sanitize_cwd(t.get('cwd')),
                'panes_count': p_cnt,
            })
    return {
        'id': ws_id,
        'name': sanitize_display_str(item.get('name'), max_len=128, default=ws_id),
        'owner_client_id': sanitize_display_str(item.get('owner_client_id'), max_len=128, default=''),
        'owner_host': sanitize_display_str(item.get('owner_host'), max_len=128, default=''),
        'generation': _coerce_int(item.get('generation'), 0, minimum=0),
        'updated_at': _coerce_float(item.get('updated_at'), 0.0),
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
        non_empty = [t for t in tabs_in if (t.get('panes') or [])]
        if non_empty:
            ws['tabs'] = non_empty
            ws['active_tab_idx'] = min(_coerce_int(ws.get('active_tab_idx'), 0), len(non_empty) - 1)
            ws['_resurrecting'] = True
            return ws
        seq = max(1, int(ws.get('next_pane_seq') or 1))
        ws['next_pane_seq'] = seq + 1
        ws['active_tab_idx'] = 0
        ws['tabs'] = [make_default_tab(ws['id'], seq)]
        return ws

    new_tabs: list[dict[str, Any]] = []
    old_active_tab = _coerce_int(ws.get('active_tab_idx'), 0)
    new_active_tab = 0
    for tidx, tab in enumerate(tabs_in):
        panes = [p for p in (tab.get('panes') or []) if p.get('shpool_session') in live_sessions]
        if not panes:
            continue
        if tidx == old_active_tab:
            new_active_tab = len(new_tabs)
        keep_ids = {int(p['id']) for p in panes}
        pane_ids = [int(p['id']) for p in panes]
        active_pid = _coerce_int(tab.get('active_pane_id'), pane_ids[0], minimum=1)
        if active_pid not in keep_ids:
            active_pid = pane_ids[0]
        tab_layout_name = sanitize_layout_name(tab.get('layout_name'))
        lstate = _rebuild_layout_state(
            tab.get('layout_state'),
            pane_ids,
            active_pid,
            layout_name=tab_layout_name,
        )
        new_tabs.append({
            'title': tab.get('title') or '',
            'layout_name': tab_layout_name,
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


# --- Single shared managed-pane launch argv builder (B1-3 / C-4) ---

def build_managed_pane_launch_args(
    host: str,
    session: str,
    *,
    cwd: str = '',
    ws_id: str = '',
    ws_name: str = '',
    client_id: str = '',
    pin_icon: str = '',
    notify_suppress: bool = False,
    notify_always: bool = False,
    notify_priority: str = '',
    aux: bool = False,
    aux_role: str = '',
    title: str = '',
    exec_cmd: str = '',
    resurrect_cmd: str = '',
    prefill_cmd: str = '',
    serialized_id: int | None = None,
    launch_type: str | None = None,
    location: str | None = None,
    add_to_session: str | None = None,
    extra_opts: list[str] | None = None,
) -> list[str]:
    """Build Kitty `launch` / `Session.add_window` argv list for a managed `ssh.py` pane.

    Every untrusted value is passed in `--flag=<value>` single-token form so
    Kitty's `kitty.launch._launch` can NEVER substitute `@selection` /
    `@first-line-on-screen` / `@active-kitty-window-id` placeholders (C-4).
    """
    valid_host = ssh_util.LOCAL_HOST_ALIAS if ssh_util.is_local_host(host) else ssh_util.validate_host(host)
    valid_sess = zmx.validate_session_name(session)
    valid_ws_id = validate_ws_id(ws_id) if ws_id else ''
    clean_ws_name = sanitize_display_str(ws_name, max_len=128, default=valid_ws_id) if valid_ws_id else ''
    clean_cwd = sanitize_cwd(cwd)
    clean_pin = sanitize_display_str(pin_icon, max_len=32, default='')
    clean_nprio = sanitize_display_str(notify_priority, max_len=16, default='').lower()
    if clean_nprio not in ('low', 'normal', 'high', 'none'):
        clean_nprio = ''
    clean_aux_role = sanitize_aux_role(aux_role)
    clean_title = sanitize_display_str(title, max_len=128, default='')
    clean_cid = sanitize_display_str(client_id, max_len=128, default='')
    clean_exec = sanitize_display_str(exec_cmd, max_len=MAX_EXEC_CMD_LEN, default='')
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
    if clean_title and not any(str(o).startswith('--title=') for o in (extra_opts or ())):
        argv.append(f'--title={clean_title}')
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
    if notify_suppress:
        argv.append('--var=notify_suppress=1')
    if notify_always:
        argv.append('--var=notify_always=1')
    if clean_nprio:
        argv.append(f'--var=notify_priority={clean_nprio}')
    if aux:
        argv.append('--var=kmux_aux_pane=1')
    if clean_aux_role:
        argv.append(f'--var=kmux_aux_role={clean_aux_role}')

    use_mux = (
        not ssh_util.is_local_host(valid_host)
        and mux_config.resolve_transport(valid_host) == 'mux'
        and os.path.isfile(MUX_ATTACH_SCRIPT)
    )
    wrapper_script = MUX_ATTACH_SCRIPT if use_mux else SHPOOL_SSH_SCRIPT
    # Single-token `--flag=<value>` prevents Kitty `@selection` argv substitution (C-4)
    argv.extend([PYTHON_BIN, wrapper_script, f'--session={valid_sess}'])
    if valid_ws_id:
        argv.append(f'--ws-id={valid_ws_id}')
    if clean_cid:
        argv.append(f'--client-id={clean_cid}')
    if clean_cwd:
        argv.append(f'--dir={clean_cwd}')
    if clean_exec:
        argv.append(f'--exec-cmd={clean_exec}')
    elif clean_resurrect:
        argv.append(f'--resurrect-cmd={clean_resurrect}')
    elif clean_prefill:
        argv.append(f'--prefill-cmd={clean_prefill}')
    if not ssh_util.is_local_host(valid_host):
        argv.append('--no-auto-wake')
    argv.extend(['--', valid_host])
    return argv


# --- Programmatic Kitty Session builders ---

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
                notify_suppress=bool(pane.get('notify_suppress')),
                notify_always=bool(pane.get('notify_always')),
                notify_priority=pane.get('notify_priority') or '',
                aux=bool(pane.get('aux')),
                aux_role=pane.get('aux_role') or '',
                title=pane.get('title') or '',
                exec_cmd=pane.get('exec_cmd') or '',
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
        # E-7a: Include the tab's actual splits layout (e.g. splits:split_axis=horizontal) in enabled_layouts
        enabled_list: list[str] = []
        lstate_d = tab.get('layout_state') if isinstance(tab.get('layout_state'), dict) else {}
        cand_layouts: list[str] = [tab['layout_name']]
        if isinstance(lstate_d.get('last_used_layout'), str):
            cand_layouts.append(lstate_d['last_used_layout'])
        if isinstance(lstate_d.get('other_layouts'), dict):
            for oname in lstate_d['other_layouts']:
                if isinstance(oname, str):
                    cand_layouts.append(oname)
        cand_layouts.extend(['splits:split_axis=vertical', 'stack'])
        for cl in cand_layouts:
            if cl and cl not in enabled_list:
                enabled_list.append(cl)
        tabs_spec.append({
            'title': tab['title'],
            'layout_name': tab['layout_name'],
            'enabled_layouts': ','.join(enabled_list),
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
    *,
    reason: str = 'taken_over',
) -> dict[str, Any]:
    """Return a structured, injection-proof spec for the 'Taken over' / 'Rebooted' placeholder tab."""
    valid_host = ssh_util.LOCAL_HOST_ALIAS if ssh_util.is_local_host(host) else ssh_util.validate_host(host)
    valid_ws_id = validate_ws_id(ws_id)
    clean_ws_name = sanitize_display_str(ws_name, max_len=128, default=valid_ws_id)
    clean_owner = sanitize_display_str(new_owner_host, max_len=128, default='another client')
    clean_reason = 'rebooted' if reason == 'rebooted' else 'taken_over'
    argv = [
        '--var=shpool_reattach_placeholder=1',
        f'--var=shpool_host={valid_host}',
        f'--var=shpool_ws_id={valid_ws_id}',
        f'--var=shpool_ws_name={clean_ws_name}',
        PYTHON_BIN,
        REATTACH_SCRIPT,
        f'--host={valid_host}',
        f'--ws-id={valid_ws_id}',
        f'--ws-name={clean_ws_name}',
        f'--owner={clean_owner}',
        f'--reason={clean_reason}',
        f'--os-wid={int(os_wid)}',
    ]
    return {
        'host': valid_host,
        'ws_id': valid_ws_id,
        'ws_name': clean_ws_name,
        'owner_host': clean_owner,
        'reason': clean_reason,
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
    reason: str = 'taken_over',
) -> tuple[Any, dict[str, Any]]:
    """Build a programmatic `kitty.session.Session` for the 'Taken over' / 'Rebooted' placeholder tab."""
    from kitty.session import Session

    spec = build_reattach_session_spec(host, ws_id, ws_name, new_owner_host, os_wid, reason=reason)
    sess = Session()
    if session_name:
        sess.session_name = session_name
    sess.add_tab(opts, spec['ws_name'])
    sess.add_window(list(spec['argv']))
    sess.focus()
    return (sess, spec)
