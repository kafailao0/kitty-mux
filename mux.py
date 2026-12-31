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
import subprocess
import sys
import time
from typing import Any, Callable

from . import config as mux_config
from . import manifest
from . import paths
from . import registry
from . import remote_context
from . import ssh_util
from . import ws_sync
from . import zmx

WORKSPACE_DIR_REMOTE = '$HOME/.local/state/kitty-mux/workspaces'
LOCAL_HOST_ALIAS = ssh_util.LOCAL_HOST_ALIAS
_PKG_DIR = os.path.dirname(os.path.realpath(__file__))
REMOTE_HELPER_PATH = os.path.join(_PKG_DIR, 'remote_helper.py')
SHPOOL_SSH_SCRIPT = manifest.SHPOOL_SSH_SCRIPT
REATTACH_SCRIPT = manifest.REATTACH_SCRIPT
PYTHON_BIN = manifest.PYTHON_BIN
SSH_BIN = ssh_util.get_ssh_bin()

_REMOTE_HELPER_CACHE: tuple[float, str] | None = None


def _load_remote_helper_src() -> str:
    global _REMOTE_HELPER_CACHE
    try:
        mt = os.stat(REMOTE_HELPER_PATH).st_mtime
    except OSError:
        mt = 0.0
    if _REMOTE_HELPER_CACHE is not None and _REMOTE_HELPER_CACHE[0] == mt:
        return _REMOTE_HELPER_CACHE[1]
    with open(REMOTE_HELPER_PATH, encoding='utf-8') as f:
        src = f.read()
    _REMOTE_HELPER_CACHE = (mt, src)
    return src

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
    """Fast local read of workspaces/*.json (no subprocess, honours KITTY_MUX_WORKSPACES_DIR)."""
    owners: dict[str, dict[str, Any]] = {}
    ws_dir = paths.workspaces_dir()
    if not os.path.isdir(ws_dir):
        return owners
    try:
        for entry in os.listdir(ws_dir):
            if not entry.endswith('.json') or entry.startswith('.'):
                continue
            full = os.path.join(ws_dir, entry)
            with suppress(Exception):
                with open(full, encoding='utf-8') as f:
                    d = json.load(f)
                wid = d.get('id')
                if wid:
                    owners[wid] = {
                        'owner_client_id': d.get('owner_client_id', ''),
                        'owner_host': d.get('owner_host', ''),
                        'name': d.get('name', ''),
                        'generation': manifest._coerce_int(d.get('generation'), 0, minimum=0),
                    }
    except OSError:
        pass
    return owners


# --- Remote SSH JSON operations (stateless, backed by remote_helper.py) ---


def maybe_wake_host(host: str, quiet: bool = True, *, force: bool = False) -> bool:
    """Wake a sleeping LAN host via Wake-on-LAN only when forced or `# wol-auto yes` is set."""
    try:
        from . import ssh as shpool_ssh
        cfg = shpool_ssh._load_wol_config(host)
        if not cfg:
            return False
        if not force and not bool(cfg.get('auto_wake', False)):
            return False
        return bool(shpool_ssh._maybe_wake_host(host, SSH_BIN, wol_cfg=cfg, force=force, quiet=quiet))
    except Exception:
        return False


def wake_host_interactive(
    host: str,
    *,
    force: bool = False,
    on_status: Callable[[str, str], None] | None = None,
) -> tuple[bool, bool, str]:
    """Wake a WoL-configured host for an explicit user connect/wake action (e.g. kmux picker).

    Returns `(attempted, awake_ok, detail)`:
      - `attempted=False`: host has no WoL config, is already reachable, or is off-LAN (when
        `force=False`); caller should proceed straight to connecting.
      - `attempted=True, awake_ok=True`: WoL was sent and the host responded on SSH.
      - `attempted=True, awake_ok=False`: WoL failed to send or timed out waiting for the host.
    """
    if not host or is_local_host(host):
        return (False, True, '')
    try:
        from . import ssh as shpool_ssh
        cfg = shpool_ssh._load_wol_config(host)
        if not cfg:
            return (False, True, '')
        last_status: list[tuple[str, str]] = []

        def _track_status(state: str, msg: str) -> None:
            last_status.append((state, msg))
            if on_status is not None:
                with suppress(Exception):
                    on_status(state, msg)

        sent = bool(
            shpool_ssh._maybe_wake_host(
                host,
                SSH_BIN,
                wol_cfg=cfg,
                force=force,
                quiet=True,
                on_status=_track_status,
            )
        )
        if not sent:
            if force:
                return (True, False, f'Failed to send Wake-on-LAN packet to {host}')
            return (False, True, '')
        if last_status and last_status[-1][0] == 'ok':
            return (True, True, last_status[-1][1])
        detail = last_status[-1][1] if last_status else f'{host} did not respond'
        return (True, False, detail)
    except Exception as exc:
        if force:
            return (True, False, str(exc))
        return (False, True, '')


def is_wol_host(host: str) -> bool:
    """Return True if `host` has Wake-on-LAN configured in ~/.ssh/config."""
    try:
        from . import ssh as shpool_ssh
        return bool(shpool_ssh.is_wol_host(host))
    except Exception:
        return False


def is_wol_host_awake(host: str) -> bool:
    """Passively check whether a WoL-configured host is already awake (never sends WoL)."""
    try:
        from . import ssh as shpool_ssh
        return bool(shpool_ssh.is_wol_host_awake(host, ssh_bin=SSH_BIN))
    except Exception:
        return True


def _run_remote_mux(
    host: str,
    op_args: list[str],
    stdin_payload: dict[str, Any] | None = None,
    timeout: float = 5.0,
    batch_mode: bool = False,
    allow_wake: bool = True,
    mux_only: bool | None = None,
) -> tuple[bool, dict[str, Any], str]:
    inp = json.dumps(stdin_payload) if stdin_payload is not None else ''
    if is_local_host(host):
        try:
            res = subprocess.run(
                [PYTHON_BIN, REMOTE_HELPER_PATH, *op_args],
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

    helper_src = _load_remote_helper_src()
    from . import mux_bridge
    rpc_params: dict[str, Any] = {
        'argv': ['python3', '-c', helper_src, *op_args],
        'timeout_ms': max(500, int(float(timeout) * 1000)),
    }
    if inp:
        rpc_params['stdin'] = inp
    ok_rpc, res_rpc, err_rpc = mux_bridge.rpc_call(
        host,
        'exec',
        rpc_params,
        timeout=timeout,
        require_cached_tunnel=True,
    )
    if ok_rpc and isinstance(res_rpc, dict):
        rc = int(res_rpc.get('exit_code', 1))
        stdout_s = str(res_rpc.get('stdout') or '')
        stderr_s = str(res_rpc.get('stderr') or '')
        if rc != 0:
            err = (stderr_s or stdout_s or '').strip()
            return (False, {}, err or f'remote mux exited {rc}')
        raw = stdout_s.strip()
        if not raw:
            return (False, {}, 'empty response from remote')
        try:
            data = json.loads(raw.splitlines()[-1])
            return (bool(data.get('ok', False)), data, str(data.get('error') or ''))
        except Exception as err:
            return (False, {}, f'invalid json: {err}')
    if not ok_rpc and err_rpc and err_rpc not in mux_bridge.RPC_FALLBACK_ERRORS:
        return (False, {}, err_rpc)

    eff_mux_only = batch_mode if mux_only is None else bool(mux_only)
    if allow_wake and not batch_mode and not eff_mux_only:
        maybe_wake_host(host, quiet=True)
    use_mux_only = False
    cm_cfg = ssh_util.get_control_master_config_cached(host)
    if cm_cfg.get('enabled'):
        if eff_mux_only:
            if not ssh_util.is_control_master_alive(host):
                return (False, {}, 'control master offline')
            use_mux_only = True
        else:
            cm_ok, _cm_rc = ssh_util.ensure_control_master(host, connect_timeout=4)
            if not cm_ok:
                detail = ssh_util.get_last_bootstrap_error(host)
                return (False, {}, detail or 'control master bootstrap failed')
            use_mux_only = True
    quoted_args = ' '.join(ssh_util.quote_remote_arg(a) for a in op_args)
    remote_cmd = f'python3 -c {ssh_util.quote_remote_arg(helper_src)} {quoted_args}'
    try:
        ssh_cmd = ssh_util.ssh_argv(
            host,
            remote_cmd,
            disable_tty=True,
            batch_mode=batch_mode,
            mux_only=use_mux_only,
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


def list_workspaces(host: str, timeout: float = 12.0, *, mux_only: bool = False) -> tuple[list[dict[str, Any]], str | None]:
    ok, data, err = _run_remote_mux(host, ['list'], timeout=timeout, batch_mode=mux_only, mux_only=mux_only)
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
    *,
    timeout: float = 6.0,
    allow_wake: bool = True,
) -> tuple[dict[str, Any] | None, str | None]:
    try:
        valid_ws_id = manifest.validate_ws_id(ws_id)
    except manifest.ManifestValidationError as verr:
        return (None, str(verr))
    cid, ohost = get_client_identity()
    ok, data, err = _run_remote_mux(
        host,
        ['claim', valid_ws_id, client_id or cid, owner_host or ohost],
        timeout=timeout,
        allow_wake=allow_wake,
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
    if data.get('zmx_ok', True):
        live_set = set(data.get('live_sessions') or ())
        pruned = prune_dead_panes(validated, live_set)
    else:
        pruned = validated
    raw_missing = data.get('missing_cwds')
    if pruned.get('_resurrecting') and isinstance(raw_missing, list):
        missing_cwds = [str(c).strip() for c in raw_missing if isinstance(c, str) and str(c).strip()]
        if missing_cwds:
            pruned['_missing_cwds'] = missing_cwds
    if data.get('rebooted'):
        pruned['_rebooted'] = True
    return (pruned, None)


def save_workspace(
    host: str,
    ws_data: dict[str, Any],
    expected_client_id: str,
    timeout: float = 4.0,
    batch_mode: bool = True,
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
        batch_mode=batch_mode,
    )


def transfer_panes(
    host: str,
    src_ws_id: str,
    dst_ws_id: str,
    sessions: list[str],
    client_id: str,
    *,
    dst_payload: dict[str, Any] | None = None,
    timeout: float = 5.0,
) -> tuple[bool, dict[str, Any], str]:
    """Atomically transfer ``sessions`` from ``src_ws_id`` to ``dst_ws_id`` under remote flock (P0-5)."""
    valid_sessions = [s for s in sessions if zmx.is_valid_session_name(s)]
    if not src_ws_id or not valid_sessions:
        return (False, {}, 'missing source workspace or valid sessions')
    clean_dst: dict[str, Any] | None = None
    if dst_payload is not None:
        try:
            clean_dst = manifest.validate_manifest(dst_payload)
        except manifest.ManifestValidationError as verr:
            return (False, {}, f'invalid destination manifest: {verr}')
    req = {
        'src_ws_id': src_ws_id,
        'dst_ws_id': dst_ws_id or '',
        'sessions': valid_sessions,
        'client_id': client_id or '',
        'dst_payload': clean_dst,
    }
    return _run_remote_mux(host, ['transfer_panes'], stdin_payload=req, timeout=timeout, batch_mode=True)


def kill_workspace_panes(
    host: str,
    ws_id: str,
    sessions: list[str],
    client_id: str,
    *,
    timeout: float = 5.0,
) -> tuple[bool, dict[str, Any], str]:
    """Owner-gated kill of specific zmx PTYs on ``host`` (P0-3)."""
    valid_sessions = [s for s in sessions if zmx.is_valid_session_name(s)]
    if not valid_sessions:
        return (True, {'killed': []}, '')
    req = {
        'ws_id': ws_id or '',
        'sessions': valid_sessions,
        'client_id': client_id or '',
    }
    return _run_remote_mux(host, ['kill_panes'], stdin_payload=req, timeout=timeout, batch_mode=True)


def resolve_host_memberships(host: str, timeout: float = 5.0) -> tuple[bool, dict[str, dict[str, Any]], str]:
    """Return ``{zmx_session: {ws_id, ws_name, owner_client_id, generation, rev}}`` from manifests on ``host``."""
    ok, data, err = _run_remote_mux(host, ['resolve_memberships'], timeout=timeout, batch_mode=True)
    if not ok:
        return (False, {}, err or 'resolve_memberships failed')
    raw = data.get('memberships')
    return (True, raw if isinstance(raw, dict) else {}, '')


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


def _window_to_group_id_map(tab: Any, win_id_map: dict[int, int]) -> dict[int, int]:
    """Map Kitty Splits window-GROUP ids (not window ids!) to normalized pane ids (P0-6 #9.7)."""
    group_map: dict[int, int] = {}
    windows_obj = getattr(tab, 'windows', None)
    groups = getattr(windows_obj, 'groups', None) if windows_obj is not None else None
    if groups is not None:
        for g in groups:
            gid = getattr(g, 'id', None)
            if gid is None:
                continue
            for gw in getattr(g, 'windows', ()) or ():
                wid = getattr(gw, 'id', None)
                if wid in win_id_map:
                    group_map[int(gid)] = win_id_map[wid]
                    break
    if group_map:
        return group_map
    # Fallback for test stubs without WindowList.groups
    return dict(win_id_map)


def _find_splits_layout(tab: Any) -> tuple[str, Any]:
    """Locate the tab's live Splits layout object even when currently zoomed in ``stack`` (P0-6 #9.8)."""
    cur_layout = getattr(tab, 'current_layout', None)
    cur_name = getattr(tab, '_current_layout_name', '') or getattr(cur_layout, 'name', '') or ''
    if cur_layout is not None and getattr(cur_layout, 'name', '') == 'splits':
        key = cur_name if cur_name.startswith('splits') else 'splits:split_axis=vertical'
        if key == 'splits':
            key = 'splits:split_axis=vertical'
        return (key, cur_layout)
    used = getattr(tab, '_used_layouts', None)
    if isinstance(used, dict):
        for lname, lobj in used.items():
            if getattr(lobj, 'name', '') == 'splits' or str(lname).startswith('splits'):
                key = str(lname) if str(lname).startswith('splits') else 'splits:split_axis=vertical'
                if key == 'splits':
                    key = 'splits:split_axis=vertical'
                return (key, lobj)
    for cand in getattr(tab, 'enabled_layouts', ()) or ():
        if getattr(cand, 'name', '') == 'splits':
            return ('splits:split_axis=vertical', cand)
    return ('splits:split_axis=vertical', None)


def _build_tab_layout_state(
    tab: Any,
    panes: list[dict[str, Any]],
    win_id_map: dict[int, int],
    active_pid: int,
    layout_name: str,
) -> dict[str, Any]:
    pane_ids = [p['id'] for p in panes]
    groups = [{'id': pid, 'window_ids': [pid]} for pid in pane_ids]
    active_g_idx = pane_ids.index(active_pid) if active_pid in pane_ids else 0
    splits_key, splits_layout = _find_splits_layout(tab)
    group_id_map = _window_to_group_id_map(tab, win_id_map)

    splits_state: dict[str, Any] | None = None
    if splits_layout is not None and hasattr(splits_layout, 'layout_state'):
        try:
            raw_state = splits_layout.layout_state()
            remapped_pairs = _remap_pairs(raw_state.get('pairs'), group_id_map)
            splits_state = {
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
                'last_used_layout': splits_key,
            }
        except Exception:
            splits_state = None

    if splits_state is None:
        splits_state = manifest._rebuild_splits_state(None, pane_ids, active_pid)

    if layout_name.split(':', 1)[0] == 'stack':
        # E-7b: Top-level class='Stack' so Kitty's Stack.unserialize accepts it, with Splits in other_layouts!
        return {
            'class': 'Stack',
            'pairs': splits_state['pairs'],
            'all_windows': splits_state['all_windows'],
            'other_layouts': {splits_key: splits_state},
            'last_used_layout': splits_key,
        }
    return splits_state


def serialize_tab_manager_to_workspace(
    tm: Any,
    ws_meta: dict[str, Any],
    shpool_state_mod: Any = None,
) -> dict[str, Any] | None:
    """Serialize a live workspace session inside `tm` into a server-ready workspace JSON."""
    state_mod = shpool_state_mod or registry
    host = ws_meta['host']
    ws_id = ws_meta['ws_id']
    sname = (ws_meta.get('session_name') or '').strip() or state_mod.make_kitty_session_name(host, ws_id)
    tabs_out: list[dict[str, Any]] = []
    max_seq = int(ws_meta.get('next_pane_seq') or 1)
    active_tab = getattr(tm, 'active_tab', None)
    active_tab_idx = 0

    # Non-blocking lookup of cached per-session CWDs and foreground commands (telemetry is single source of truth)
    cached_cwds: dict[str, str] = {}
    cached_cmds: dict[str, tuple[str, str]] = {}
    cached_argvs: dict[str, tuple[str, list[str]]] = {}
    cached_envs: dict[str, dict[str, str]] = {}
    with suppress(Exception):
        tmod = sys.modules.get('kitty_mux.telemetry')
        if tmod is not None and hasattr(tmod, 'get_host_telemetry'):
            tm_metrics = tmod.get_host_telemetry(host)
            if isinstance(tm_metrics, dict):
                if isinstance(tm_metrics.get('session_cwds'), dict):
                    cached_cwds.update(tm_metrics['session_cwds'])
                if isinstance(tm_metrics.get('session_cmds'), dict):
                    cached_cmds.update(tm_metrics['session_cmds'])
                if isinstance(tm_metrics.get('session_cmd_argvs'), dict):
                    cached_argvs.update(tm_metrics['session_cmd_argvs'])
                if isinstance(tm_metrics.get('session_cmd_envs'), dict):
                    cached_envs.update(tm_metrics['session_cmd_envs'])

    for tab in getattr(tm, 'tabs', ()):
        if not _tab_belongs_to_session(tab, sname, host, ws_id, state_mod):
            continue
        win_list = [w for w in getattr(tab, 'windows', ()) if not getattr(w, 'destroyed', False)]
        panes: list[dict[str, Any]] = []
        id_map: dict[int, int] = {}
        active_win = getattr(tab, 'active_window', None)
        active_pid = 1

        for w in win_list:
            if registry.is_placeholder_window(w) or registry.is_overlay_window(w, tab):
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
            if (uv.get('notify_suppress') or '').strip() == '1':
                pane_obj['notify_suppress'] = True
            if (uv.get('notify_always') or '').strip() == '1':
                pane_obj['notify_always'] = True
            nprio = (uv.get('notify_priority') or '').strip().lower()
            if nprio in ('low', 'normal', 'high', 'none'):
                pane_obj['notify_priority'] = nprio
            ident = registry.resolve_pane_identity(w, register=False) or {}
            if ident.get('aux'):
                pane_obj['aux'] = True
            aux_role = manifest.sanitize_aux_role(ident.get('aux_role'))
            if aux_role:
                pane_obj['aux_role'] = aux_role
            pane_title = manifest.sanitize_display_str(ident.get('pane_title'), max_len=128, default='')
            if pane_title:
                pane_obj['title'] = pane_title
            exec_cmd = manifest.sanitize_display_str(ident.get('exec_cmd'), max_len=manifest.MAX_EXEC_CMD_LEN, default='')
            if exec_cmd:
                pane_obj['exec_cmd'] = exec_cmd
            else:
                cmd_info = cached_cmds.get(sess)
                argv_info = cached_argvs.get(sess)
                env_info = cached_envs.get(sess)
                if cmd_info and (cmd_info[0] or cmd_info[1]):
                    lossless_argv = argv_info[1] if argv_info else None
                    res_cmd = mux_config.resolve_resurrect_command(
                        cmd_info[0], cmd_info[1], argv=lossless_argv, env=env_info
                    )
                    if res_cmd:
                        pane_obj['cmd'] = res_cmd
                    else:
                        pf_cmd = mux_config.resolve_prefill_command(cmd_info[0], cmd_info[1], env=env_info)
                        if pf_cmd:
                            pane_obj['prefill_cmd'] = pf_cmd
            panes.append(pane_obj)

        if not panes:
            continue

        if tab is active_tab:
            active_tab_idx = len(tabs_out)

        in_tab_state: dict[str, Any] | None = None
        with suppress(Exception):
            ctl_mod = sys.modules.get('kitty_mux.ctl_server')
            get_st = getattr(ctl_mod, 'get_in_tab_overlay_tab_state', None) if ctl_mod is not None else None
            if callable(get_st):
                in_tab_state = get_st(getattr(tab, 'id', None))

        if active_win is not None and getattr(active_win, 'id', None) not in id_map:
            prev_awid = in_tab_state.get('prev_active_wid') if in_tab_state else None
            if prev_awid in id_map:
                active_pid = id_map[prev_awid]
            else:
                parent_w = registry.in_pane_overlay_parent(tab, active_win)
                parent_wid = getattr(parent_w, 'id', None) if parent_w is not None else None
                if parent_wid in id_map:
                    active_pid = id_map[parent_wid]

        cur_layout = getattr(tab, 'current_layout', None)
        layout_name = getattr(tab, '_current_layout_name', '') or getattr(cur_layout, 'name', '') or 'splits:split_axis=vertical'
        if in_tab_state and in_tab_state.get('switched_to_stack') and layout_name.split(':', 1)[0] == 'stack':
            prev_ln = str(in_tab_state.get('prev_layout_name') or '').strip()
            if prev_ln:
                layout_name = prev_ln
        if layout_name == 'splits':
            layout_name = 'splits:split_axis=vertical'

        lstate = _build_tab_layout_state(tab, panes, id_map, active_pid, layout_name)
        explicit_title = (getattr(tab, 'name', '') or '').strip()
        if not explicit_title:
            cand_wins = (
                [active_win]
                if (active_win is not None and not getattr(active_win, 'destroyed', False))
                else []
            ) + [w for w in win_list if w is not active_win]
            for w in cand_wins:
                tn = ((getattr(w, 'user_vars', None) or {}).get('tab_name') or '').strip()
                if tn:
                    explicit_title = manifest.sanitize_display_str(tn, max_len=128, default='')
                    if explicit_title:
                        break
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
        'rev': int(ws_meta.get('rev') or 0),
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
    focus_tab_idx: int | None = None,
) -> int | None:
    """Open a claimed remote workspace in a new dedicated Kitty OS window (programmatic Session)."""
    from kitty.fast_data_types import focus_os_window, get_options
    from kitty.session import append_to_session_history

    cid, ohost = get_client_identity()
    eff_cid = client_id or cid
    try:
        clean_ws = manifest.validate_manifest(ws_data)
        if focus_tab_idx is not None and clean_ws.get('tabs'):
            clean_ws['active_tab_idx'] = max(0, min(int(focus_tab_idx), len(clean_ws['tabs']) - 1))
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
        registry.register_tabs_panes(tabs, host=host, ws_id=ws_id, ws_name=ws_name, ws_data=clean_ws)
    shpool_state_mod.register_os_window_workspace(
        os_wid,
        host=host,
        ws_id=ws_id,
        ws_name=ws_name,
        client_id=eff_cid,
        owner_host=owner_host or ohost,
        generation=int(clean_ws.get('generation') or 1),
        next_pane_seq=int(clean_ws.get('next_pane_seq') or 2),
        rev=int(clean_ws.get('rev') or 0),
        session_name=sname,
    )
    ws_sync.reset_saved_sig(host, ws_id)
    ws_sync.save_desired_open_workspaces()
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
    *,
    focus_tab_idx: int | None = None,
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
            if focus_tab_idx is not None and 0 <= focus_tab_idx < len(sess_tabs):
                target_tab = sess_tabs[focus_tab_idx]
            if target_tab is None:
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
    focus_tab_idx: int | None = None,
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
            boss, host, ws_data, shpool_state_mod, client_id=client_id, owner_host=owner_host, focus_tab_idx=focus_tab_idx
        ) is not None

    cid, ohost = get_client_identity()
    eff_cid = client_id or cid
    try:
        clean_ws = manifest.validate_manifest(ws_data)
        if focus_tab_idx is not None and clean_ws.get('tabs'):
            clean_ws['active_tab_idx'] = max(0, min(int(focus_tab_idx), len(clean_ws['tabs']) - 1))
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
        rev=int(clean_ws.get('rev') or 0),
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
        registry.register_tabs_panes(new_tabs, host=host, ws_id=ws_id, ws_name=ws_name, ws_data=clean_ws)
        if new_tabs:
            active_idx = int(clean_ws.get('active_tab_idx') or 0)
            active_idx = max(0, min(active_idx, len(new_tabs) - 1))
            with suppress(Exception):
                tm.set_active_tab(new_tabs[active_idx])
    finally:
        shpool_state_mod.set_os_window_detaching(os_wid, False, session_name=sname)
    ws_sync.reset_saved_sig(host, ws_id)
    ws_sync.save_desired_open_workspaces()
    with suppress(Exception):
        append_to_session_history(sname)
    with suppress(Exception):
        focus_os_window(os_wid)
    with suppress(Exception):
        tm.mark_tab_bar_dirty()
    return True


def open_rebooted_workspace_placeholder(
    boss: Any,
    os_wid: int | None,
    host: str,
    ws_data: dict[str, Any],
    shpool_state_mod: Any,
    client_id: str | None = None,
    owner_host: str | None = None,
) -> int | None:
    """Open a workspace in paused `'rebooted'` placeholder state so saved manifest CWDs stay intact."""
    from kitty.fast_data_types import focus_os_window, get_options
    from kitty.session import append_to_session_history

    cid, ohost = get_client_identity()
    eff_cid = client_id or cid
    try:
        clean_ws = manifest.validate_manifest(ws_data)
        ws_id = clean_ws['id']
        ws_name = clean_ws['name']
        if shpool_state_mod.find_workspace(host, ws_id) is not None:
            return None
        sname = shpool_state_mod.make_kitty_session_name(host, ws_id)
        os_map = getattr(boss, 'os_window_map', None) or {}
        target_ow = os_wid if (os_wid is not None and os_wid in os_map) else None
        session_obj, spec = manifest.build_reattach_session(
            host=host,
            ws_id=ws_id,
            ws_name=ws_name,
            new_owner_host='',
            os_wid=target_ow or 0,
            opts=get_options(),
            session_name=sname,
            reason='rebooted',
        )
    except (manifest.ManifestValidationError, ValueError):
        return None

    with suppress(Exception):
        from . import ctl_server
        ctl_server.ensure_host_server(boss, LOCAL_HOST_ALIAS)
        ctl_server.ensure_host_server(boss, host)

    ws_sync.clear_save_slot(host, ws_id)
    tm = None
    if target_ow is not None:
        tm = os_map.get(target_ow)
        if tm is None:
            return None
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
            target_ow,
            host=host,
            ws_id=ws_id,
            ws_name=spec['ws_name'],
            client_id=eff_cid,
            owner_host=owner_host or ohost,
            generation=int(clean_ws.get('generation') or 1),
            next_pane_seq=int(clean_ws.get('next_pane_seq') or 2),
            rev=int(clean_ws.get('rev') or 0),
            detached=True,
            detaching=True,
            rebooted=True,
            session_name=sname,
        )
        if not reg_sn:
            return None
        try:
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
            if new_tabs:
                with suppress(Exception):
                    tm.set_active_tab(new_tabs[0])
        finally:
            shpool_state_mod.set_os_window_detaching(target_ow, False, session_name=sname)
        actual_ow = target_ow
    else:
        actual_ow = boss.add_os_window(startup_session=session_obj)
        tm = (getattr(boss, 'os_window_map', None) or {}).get(actual_ow)
        if tm is not None:
            tabs = list(getattr(tm, 'tabs', ()))
            _tag_session_windows(tabs, sname)
            registry.register_tabs_panes(
                tabs,
                host=host,
                ws_id=ws_id,
                ws_name=spec['ws_name'],
                is_placeholder=True,
            )
        shpool_state_mod.register_os_window_workspace(
            actual_ow,
            host=host,
            ws_id=ws_id,
            ws_name=spec['ws_name'],
            client_id=eff_cid,
            owner_host=owner_host or ohost,
            generation=int(clean_ws.get('generation') or 1),
            next_pane_seq=int(clean_ws.get('next_pane_seq') or 2),
            rev=int(clean_ws.get('rev') or 0),
            detached=True,
            rebooted=True,
            session_name=sname,
        )

    ws_sync.save_desired_open_workspaces()
    with suppress(Exception):
        append_to_session_history(sname)
    with suppress(Exception):
        focus_os_window(actual_ow)
    if tm is not None:
        with suppress(Exception):
            tm.mark_tab_bar_dirty()
    return actual_ow


def detach_workspace_session(
    boss: Any,
    os_wid: int,
    session_name: str,
    shpool_state_mod: Any,
) -> bool:
    """Flush latest layout, then detach a single workspace session from `os_wid` (P0-6)."""
    tm = boss.os_window_map.get(os_wid)
    meta = shpool_state_mod.get_os_window_workspace(os_wid, session_name)
    if tm is None or meta is None:
        return False
    host = meta['host']
    ws_id = meta['ws_id']
    # Synchronously flush pending layout edits BEFORE detaching (P0-6 / #7.11)
    if not meta.get('detached'):
        with suppress(Exception):
            ws_sync.flush_workspace_save(boss, os_wid, session_name=session_name, timeout=4.0)

    session_tabs = [
        t for t in getattr(tm, 'tabs', ())
        if _tab_belongs_to_session(t, session_name, host, ws_id, shpool_state_mod)
    ]
    other_tabs = [t for t in getattr(tm, 'tabs', ()) if t not in session_tabs]

    shpool_state_mod.set_os_window_detaching(os_wid, True, session_name=session_name)
    if other_tabs:
        with suppress(Exception):
            tm.set_active_tab(other_tabs[-1])
    for t in session_tabs:
        with suppress(Exception):
            boss.close_tab_no_confirm(t)
    shpool_state_mod.unregister_os_window_workspace(os_wid, session_name)
    ws_sync.clear_workspace(host, ws_id)
    ws_sync.save_desired_open_workspaces()
    if other_tabs:
        with suppress(Exception):
            tm.mark_tab_bar_dirty()
    return True


def move_workspace_to_os_window(
    boss: Any,
    src_os_wid: int,
    dst_os_wid: int | None,
    session_name: str,
    shpool_state_mod: Any,
    focus_tab_idx: int | None = None,
) -> int | None:
    """Move all live tabs of an attached workspace to ``dst_os_wid`` (or new OS window) preserving splits & scrollback (P0-5 / E-4e)."""
    from kitty.fast_data_types import focus_os_window

    src_tm = boss.os_window_map.get(src_os_wid)
    meta = shpool_state_mod.get_os_window_workspace(src_os_wid, session_name)
    if src_tm is None or meta is None or meta.get('detached'):
        return None
    if dst_os_wid is not None and dst_os_wid == src_os_wid:
        # F-6: Still honor focus_tab_idx when target OS window is already the source window.
        if focus_tab_idx is not None:
            switch_to_workspace_session(boss, src_os_wid, session_name, focus_tab_idx=focus_tab_idx)
        return src_os_wid
    if dst_os_wid is not None and dst_os_wid not in boss.os_window_map:
        return None

    host = meta['host']
    ws_id = meta['ws_id']
    session_tabs = [
        t for t in list(getattr(src_tm, 'tabs', ()))
        if _tab_belongs_to_session(t, session_name, host, ws_id, shpool_state_mod)
    ]
    if not session_tabs:
        return None

    active_src_tab = getattr(src_tm, 'active_tab', None)
    active_idx = 0
    if focus_tab_idx is not None:
        active_idx = max(0, min(int(focus_tab_idx), len(session_tabs) - 1))
    else:
        for idx, t in enumerate(session_tabs):
            if t is active_src_tab:
                active_idx = idx
                break

    target_os_wid = dst_os_wid
    moved_tabs: list[Any] = []
    shpool_state_mod.set_os_window_detaching(src_os_wid, True, session_name=session_name)
    try:
        for t in session_tabs:
            moved = boss._move_tab_to(t, target_os_wid)
            if moved is None:
                continue
            if target_os_wid is None:
                target_os_wid = getattr(moved, 'os_window_id', None)
                if target_os_wid is None:
                    tm_ref = getattr(moved, 'tab_manager_ref', None)
                    tm_obj = tm_ref() if callable(tm_ref) else None
                    target_os_wid = getattr(tm_obj, 'os_window_id', None) if tm_obj is not None else None
            _tag_session_windows([moved], session_name)
            moved_tabs.append(moved)
    finally:
        shpool_state_mod.set_os_window_detaching(src_os_wid, False, session_name=session_name)

    # E-4e: Only rekey when ALL tabs of the workspace moved cleanly (never rekey on partial failure)
    if target_os_wid is None or len(moved_tabs) != len(session_tabs):
        return None

    registry.rekey_workspace_os_window(src_os_wid, int(target_os_wid), session_name)
    dst_tm = boss.os_window_map.get(int(target_os_wid))
    if dst_tm is not None:
        with suppress(Exception):
            dst_tm.set_active_tab(moved_tabs[min(active_idx, len(moved_tabs) - 1)])
        with suppress(Exception):
            dst_tm.mark_tab_bar_dirty()
    if src_tm is not None:
        with suppress(Exception):
            src_tm.mark_tab_bar_dirty()
    with suppress(Exception):
        from kitty.session import append_to_session_history
        append_to_session_history(session_name)
    with suppress(Exception):
        focus_os_window(int(target_os_wid))
    with suppress(Exception):
        shpool_state_mod.sync_tab_bar_filter(boss)
    ws_sync.save_desired_open_workspaces()
    ws_sync.schedule_save(boss, int(target_os_wid), session_name=session_name)
    return int(target_os_wid)


def rebuild_workspace_in_os_window(
    boss: Any,
    os_wid: int,
    host: str,
    ws_data: dict[str, Any],
    shpool_state_mod: Any,
    client_id: str | None = None,
    owner_host: str | None = None,
    *,
    focus_tab_idx: int | None = None,
) -> bool:
    """Rebuild tabs & splits for a single workspace session inside an existing Kitty OS window."""
    from kitty.fast_data_types import focus_os_window, get_options
    from kitty.session import append_to_session_history

    tm = boss.os_window_map.get(os_wid)
    if tm is None:
        return open_workspace_in_new_os_window(
            boss,
            host,
            ws_data,
            shpool_state_mod,
            client_id=client_id,
            owner_host=owner_host,
            focus_tab_idx=focus_tab_idx,
        ) is not None

    cid, ohost = get_client_identity()
    eff_cid = client_id or cid
    try:
        ws_in = dict(ws_data)
        if focus_tab_idx is not None:
            ws_in['active_tab_idx'] = focus_tab_idx
        clean_ws = manifest.validate_manifest(ws_in)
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
        rev=int(clean_ws.get('rev') or 0),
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
        registry.register_tabs_panes(new_tabs, host=host, ws_id=ws_id, ws_name=ws_name, ws_data=clean_ws)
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
    ws_sync.reset_saved_sig(host, ws_id)
    ws_sync.save_desired_open_workspaces()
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
    *,
    reason: str = 'taken_over',
) -> bool:
    """Replace a workspace session's tabs with the Catppuccin 'Taken over' / 'Rebooted' placeholder."""
    from kitty.fast_data_types import get_options

    tm = boss.os_window_map.get(os_wid)
    if tm is None:
        return False
    sname = shpool_state_mod.make_kitty_session_name(host, ws_id)
    meta = shpool_state_mod.get_os_window_workspace(os_wid, sname)
    if meta and meta.get('detached'):
        return True

    is_rebooted = reason == 'rebooted'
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
            reason=reason,
        )
    except (manifest.ManifestValidationError, ValueError):
        return False

    if is_rebooted:
        ws_sync.clear_save_slot(host, ws_id)
    shpool_state_mod.mark_os_window_detached(
        os_wid,
        new_owner_host='' if is_rebooted else spec['owner_host'],
        session_name=sname,
        rebooted=is_rebooted,
    )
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


def transition_host_workspaces_to_rebooted(
    boss: Any,
    host: str,
    shpool_state_mod: Any,
) -> int:
    """Freeze saves and replace every attached workspace on `host` with a 'Host rebooted' resurrect card.

    Preserves the active workspace session per OS window and leaves saved server manifests untouched.
    """
    if boss is None or not host:
        return 0
    # Remember each OS window's active session so transitioning multiple workspaces doesn't hijack focus.
    active_by_ow: dict[int, str] = {}
    for ow_id, tm in list((getattr(boss, 'os_window_map', None) or {}).items()):
        cur_t = getattr(tm, 'active_tab', None)
        if cur_t is not None:
            cur_sn = shpool_state_mod.tab_session_name(cur_t)
            if cur_sn:
                active_by_ow[ow_id] = cur_sn

    targets: list[tuple[int, str, str, str]] = []
    for (os_wid, sname), meta in list(shpool_state_mod.all_workspaces().items()):
        if meta.get('host') != host or meta.get('detached') or meta.get('detaching'):
            continue
        targets.append((os_wid, sname, str(meta.get('ws_id') or ''), str(meta.get('ws_name') or meta.get('ws_id') or '')))

    count = 0
    touched_ows: set[int] = set()
    for os_wid, _sname, ws_id, ws_name in targets:
        if not ws_id:
            continue
        if transition_os_window_to_taken_over(
            boss,
            os_wid,
            host,
            ws_id,
            ws_name,
            '',
            shpool_state_mod,
            reason='rebooted',
        ):
            count += 1
            touched_ows.add(os_wid)

    for ow_id in touched_ows:
        prev_sn = active_by_ow.get(ow_id)
        if prev_sn:
            with suppress(Exception):
                switch_to_workspace_session(boss, ow_id, prev_sn)
        with suppress(Exception):
            shpool_state_mod.sync_tab_bar_filter(boss)
    return count


def reattach_all_rebooted_for_host(
    boss: Any,
    host: str,
    shpool_state_mod: Any,
) -> tuple[int, str]:
    """Trigger in-place claim & resurrect for every rebooted/detached workspace on `host`."""
    if boss is None or not host:
        return (0, 'missing host')
    from . import plugins as mux_plugins

    targets: list[tuple[int, str]] = []
    for (os_wid, _sname), meta in list(shpool_state_mod.all_workspaces().items()):
        if meta.get('host') != host or not meta.get('detached'):
            continue
        ws_id = str(meta.get('ws_id') or '')
        if ws_id:
            targets.append((os_wid, ws_id))
    if not targets:
        return (0, 'no detached workspaces for host')

    started_ref = [0]
    last_err_ref = ['']

    def _launch_all(ok_prep: bool) -> None:
        if not ok_prep:
            return
        for ow, wid in targets:
            ok_one, err_one = reattach_workspace_in_place(
                boss, ow, host, wid, shpool_state_mod, _skip_prepare=True,
            )
            if ok_one:
                started_ref[0] += 1
            elif err_one:
                last_err_ref[0] = err_one

    deferred = mux_plugins.prepare_host_before_resurrect(boss, host, _launch_all)
    if deferred:
        return (len(targets), '')
    if started_ref[0] == 0:
        return (0, last_err_ref[0] or 'no detached workspaces for host')
    return (started_ref[0], '')


def reattach_workspace_in_place(
    boss: Any,
    os_wid: int,
    host: str,
    ws_id: str,
    shpool_state_mod: Any,
    *,
    _skip_prepare: bool = False,
) -> tuple[bool, str]:
    """Async claim + rebuild of a DETACHED workspace in `os_wid` (safe to call from main thread)."""
    from . import mainthread
    from . import plugins as mux_plugins

    # D-5: Require a detached record for this exact (host, ws_id) in os_wid so a
    # placeholder can NEVER claim/rebuild a live attached workspace!
    sname = shpool_state_mod.make_kitty_session_name(host, ws_id)
    meta = shpool_state_mod.get_os_window_workspace(os_wid, sname)
    if not meta or not meta.get('detached'):
        return (False, 'workspace is not detached in this window')

    def _begin_claim() -> tuple[bool, str]:
        cur_meta = shpool_state_mod.get_os_window_workspace(os_wid, sname)
        if not cur_meta or not cur_meta.get('detached'):
            return (False, 'workspace is not detached in this window')
        if not registry.mark_attaching(host, ws_id):
            return (False, 'reattach already in progress')
        cid, ohost = get_client_identity()

        def _on_done(res: Any, exc: BaseException | None) -> None:
            registry.clear_attaching(host, ws_id)
            ws_data, err = res if (exc is None and isinstance(res, tuple)) else (None, str(exc))
            if ws_data is not None:
                # Re-verify still detached in os_wid before rebuilding
                still_meta = shpool_state_mod.get_os_window_workspace(os_wid, sname)
                if not still_meta or not still_meta.get('detached'):
                    return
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
                    missing_cwds = ws_data.get('_missing_cwds')
                    if isinstance(missing_cwds, list) and missing_cwds:
                        disp_host = mux_config.display_host_alias(host)
                        sample = str(missing_cwds[0])
                        scope = 'local' if is_local_host(host) else 'remote'
                        mux_plugins.notify(
                            boss,
                            f'Resurrect warning ({disp_host})',
                            f'{len(missing_cwds)} saved dir(s) unavailable (e.g. {sample}) — started in $HOME; check {scope} auth/mounts',
                        )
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

    if not _skip_prepare:
        res_ref: list[tuple[bool, str]] = [(True, '')]

        def _after_prep(ok_prep: bool) -> None:
            if not ok_prep:
                res_ref[0] = (False, 'host preparation cancelled')
                return
            res_ref[0] = _begin_claim()

        deferred = mux_plugins.prepare_host_before_resurrect(boss, host, _after_prep)
        if deferred:
            return (True, '')
        return res_ref[0]

    return _begin_claim()
