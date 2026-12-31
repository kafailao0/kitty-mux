"""Importable workspace save/sync & durable auto-reattach pipeline (P0-5 / P0-6).

Shared by BOTH ``watcher.py`` and ``kitten.py`` (fixing the broken
``sys.modules.get('kitty_mux.watcher')`` lookup because Kitty loads watcher
files via ``runpy.run_path``).

Guarantees:
  - Single-flight, latest-wins per-workspace saver:
      * Trailing debounce (1.5 s) + max-wait cap (6.0 s) so frequent spinner
        title changes cannot starve saves.
      * Signature is recorded ONLY after remote save succeeds.
      * Exponential backoff retry on transient SSH/network failures.
      * Monotonic ``rev`` tracking prevents out-of-order saves.
      * Synchronous ``flush_workspace_save`` / ``flush_all_saves`` for detach
        and ``on_quit``.
  - Durable desired-set open-workspaces snapshot:
      * Mutated only on explicit register/unregister/permanent-missing, NEVER
        deleted before auto-reattach claims finish.
      * Auto-reattach retries with exponential backoff and user notifications.
  - Overlapping attach guard via ``registry.mark_attaching`` + callback re-check.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait as cf_wait
from contextlib import suppress
import json
import threading
import time
from typing import Any

from . import json_store
from . import mainthread
from . import paths
from . import plugins
from . import registry

DEBOUNCE_SECS = 1.5
MAX_WAIT_SECS = 6.0
SAVE_BACKOFF_SECS: tuple[float, ...] = (2.0, 4.0, 8.0, 16.0, 30.0)
REATTACH_BACKOFF_SECS: tuple[float, ...] = (3.0, 6.0, 12.0, 24.0, 45.0, 60.0)
REATTACH_MAX_ATTEMPTS = 8


class _SaveSlot:
    __slots__ = (
        'dirty',
        'first_dirty_at',
        'last_dirty_at',
        'inflight',
        'last_saved_sig',
        'backoff_until',
        'consecutive_failures',
    )

    def __init__(self) -> None:
        self.dirty: bool = False
        self.first_dirty_at: float = 0.0
        self.last_dirty_at: float = 0.0
        self.inflight: bool = False
        self.last_saved_sig: str = ''
        self.backoff_until: float = 0.0
        self.consecutive_failures: int = 0


class _ReattachEntry:
    __slots__ = ('host', 'ws_id', 'ws_name', 'os_window_group', 'attempts', 'next_try_at', 'notified_failure')

    def __init__(self, host: str, ws_id: str, ws_name: str, os_window_group: int) -> None:
        self.host = host
        self.ws_id = ws_id
        self.ws_name = ws_name or ws_id
        self.os_window_group = os_window_group
        self.attempts = 0
        self.next_try_at = 0.0
        self.notified_failure = False


class _WsSyncStore:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.slots: dict[tuple[str, str], _SaveSlot] = {}
        self.pending_reattach: dict[tuple[str, str], _ReattachEntry] = {}
        self.reattach_preparing_hosts: set[str] = set()
        self.reattach_group_os_wids: dict[int, int] = {}
        self.reattach_reused_startup_win: bool = False
        self.startup_loaded: bool = False
        self.reattach_initialized: bool = False


def _migrate_store(prev: Any) -> _WsSyncStore:
    fresh = _WsSyncStore()
    if prev is None or not hasattr(prev, '__dict__'):
        return fresh
    prev_lock = getattr(prev, 'lock', None)
    if prev_lock is not None and hasattr(prev_lock, '__enter__'):
        with prev_lock:
            for k in list(fresh.__dict__.keys()):
                if k in prev.__dict__:
                    setattr(fresh, k, prev.__dict__[k])
    else:
        for k in list(fresh.__dict__.keys()):
            if k in prev.__dict__:
                setattr(fresh, k, prev.__dict__[k])
    return fresh


_STORE: _WsSyncStore = _migrate_store(globals().get('_STORE'))
_LOCK = _STORE.lock


def _ws_key(host: str, ws_id: str) -> tuple[str, str]:
    return ((host or '').strip(), (ws_id or '').strip())


def _slot_for_locked(host: str, ws_id: str) -> _SaveSlot:
    key = _ws_key(host, ws_id)
    slot = _STORE.slots.get(key)
    if slot is None:
        slot = _SaveSlot()
        _STORE.slots[key] = slot
    return slot


def compute_payload_sig(payload: dict[str, Any]) -> str:
    """Stable content signature excluding volatile timestamps/rev."""
    snap = {
        'id': payload.get('id'),
        'name': payload.get('name'),
        'next_pane_seq': payload.get('next_pane_seq'),
        'active_tab_idx': payload.get('active_tab_idx'),
        'tabs': payload.get('tabs'),
    }
    return json.dumps(snap, sort_keys=True, separators=(',', ':'))


def schedule_save(
    boss: Any,
    os_wid: int | None,
    *,
    session_name: str | None = None,
    host: str = '',
    ws_id: str = '',
) -> bool:
    """Mark a workspace dirty for single-flight debounced + max-wait saving."""
    if not (host and ws_id):
        if os_wid is None:
            return False
        meta = registry.get_os_window_workspace(os_wid, session_name=session_name)
        if not meta or meta.get('detached') or meta.get('detaching'):
            return False
        host = str(meta.get('host') or '')
        ws_id = str(meta.get('ws_id') or '')
    if not host or not ws_id:
        return False

    now = time.monotonic()
    with _LOCK:
        slot = _slot_for_locked(host, ws_id)
        if not slot.dirty:
            slot.first_dirty_at = now
        slot.dirty = True
        slot.last_dirty_at = now
    return True


def reset_saved_sig(host: str, ws_id: str) -> None:
    """Clear cached save signature (e.g., after reattach or transfer)."""
    key = _ws_key(host, ws_id)
    with _LOCK:
        slot = _STORE.slots.get(key)
        if slot is not None:
            slot.last_saved_sig = ''
            slot.consecutive_failures = 0
            slot.backoff_until = 0.0


def clear_save_slot(host: str, ws_id: str) -> None:
    """Cancel any pending save for `(host, ws_id)` without dropping pending auto-reattach."""
    key = _ws_key(host, ws_id)
    with _LOCK:
        _STORE.slots.pop(key, None)


def clear_workspace(host: str, ws_id: str) -> None:
    key = _ws_key(host, ws_id)
    with _LOCK:
        _STORE.slots.pop(key, None)
        # F-1: Also drop from pending_reattach so detaching a workspace doesn't let auto-reattach reopen it.
        _STORE.pending_reattach.pop(key, None)


def _find_live_meta_and_tm(boss: Any, host: str, ws_id: str) -> tuple[dict[str, Any] | None, Any]:
    loc = registry.find_workspace(host, ws_id)
    if loc is None:
        return (None, None)
    os_wid, sname = loc
    meta = registry.get_os_window_workspace(os_wid, session_name=sname)
    if not meta or meta.get('detached') or meta.get('detaching'):
        return (None, None)
    tm = (getattr(boss, 'os_window_map', None) or {}).get(os_wid) if boss is not None else None
    if tm is None:
        return (None, None)
    return (meta, tm)


def _apply_save_result_on_main(
    boss: Any,
    host: str,
    ws_id: str,
    sig: str,
    ok: bool,
    data: dict[str, Any],
    err: str,
    *,
    clear_inflight: bool = True,
    dispatch_dirty_at: float | None = None,
) -> bool:
    key = _ws_key(host, ws_id)
    loc = registry.find_workspace(host, ws_id)
    os_wid, sname = loc if loc is not None else (None, None)
    now = time.monotonic()

    if ok:
        with _LOCK:
            slot = _slot_for_locked(host, ws_id)
            if clear_inflight:
                slot.inflight = False
            slot.last_saved_sig = sig
            # F-1: Preserve single-flight latest-wins — only clear dirty if no newer edit arrived
            # while this save was in flight.
            if dispatch_dirty_at is None or slot.last_dirty_at <= dispatch_dirty_at:
                slot.dirty = False
                slot.first_dirty_at = 0.0
            slot.consecutive_failures = 0
            slot.backoff_until = 0.0
        if os_wid is not None and sname:
            if isinstance(data.get('rev'), int):
                registry.update_workspace_rev(os_wid, data['rev'], session_name=sname)
            srv_name = str(data.get('name') or '').strip()
            if srv_name:
                if registry.update_os_window_workspace_name(os_wid, srv_name, session_name=sname):
                    with suppress(Exception):
                        plugins.mark_tab_bars_dirty(boss)
        return True

    if err == 'taken_over':
        with _LOCK:
            _STORE.slots.pop(key, None)
        if os_wid is not None and sname and boss is not None:
            from . import mux as shpool_mux
            from . import state as shpool_state
            meta = registry.get_os_window_workspace(os_wid, session_name=sname) or {}
            ws_name = str(meta.get('ws_name') or ws_id)
            new_owner_host = str(data.get('owner_host') or 'another client')
            shpool_mux.transition_os_window_to_taken_over(
                boss, os_wid, host, ws_id, ws_name, new_owner_host, shpool_state
            )
        return False

    if err == 'host_rebooted':
        with _LOCK:
            _STORE.slots.pop(key, None)
        if boss is not None and not registry.is_quitting():
            from . import config as mux_config
            from . import mux as shpool_mux
            from . import state as shpool_state
            count = shpool_mux.transition_host_workspaces_to_rebooted(boss, host, shpool_state)
            if count > 0:
                with suppress(Exception):
                    plugins.mark_tab_bars_dirty(boss)
                with suppress(Exception):
                    disp_host = mux_config.display_host_alias(host)
                    plugins.notify(
                        boss,
                        f'Host rebooted ({disp_host})',
                        f'Paused {count} workspace(s) to protect saved state — press Enter (or a for all) when ready to resurrect',
                    )
        return False

    if err == 'stale_rev':
        if os_wid is not None and sname and isinstance(data.get('rev'), int):
            registry.update_workspace_rev(os_wid, data['rev'], session_name=sname)
        with _LOCK:
            slot = _slot_for_locked(host, ws_id)
            if clear_inflight:
                slot.inflight = False
            slot.dirty = True
            if slot.first_dirty_at <= 0:
                slot.first_dirty_at = now
            slot.last_dirty_at = now
            slot.backoff_until = now + 0.5
        return False

    # Transient failure: DO NOT record last_saved_sig; retry with exponential backoff (P0-6)
    with _LOCK:
        slot = _slot_for_locked(host, ws_id)
        if clear_inflight:
            slot.inflight = False
        slot.dirty = True
        if slot.first_dirty_at <= 0:
            slot.first_dirty_at = now
        slot.consecutive_failures += 1
        idx = min(slot.consecutive_failures - 1, len(SAVE_BACKOFF_SECS) - 1)
        slot.backoff_until = now + SAVE_BACKOFF_SECS[idx]
    return False


def process_save_tick(boss: Any, *, now: float | None = None) -> int:
    """Inspect all dirty save slots and launch single-flight async saves when due."""
    if boss is None:
        return 0
    from . import mux as shpool_mux

    t_now = time.monotonic() if now is None else float(now)
    due_keys: list[tuple[str, str]] = []
    with _LOCK:
        for key, slot in list(_STORE.slots.items()):
            if not slot.dirty or slot.inflight:
                continue
            if t_now < slot.backoff_until:
                continue
            retry_ready = slot.consecutive_failures > 0 and t_now >= slot.backoff_until
            quiet_ready = (t_now - slot.last_dirty_at) >= DEBOUNCE_SECS
            max_wait_hit = slot.first_dirty_at > 0 and (t_now - slot.first_dirty_at) >= MAX_WAIT_SECS
            if retry_ready or quiet_ready or max_wait_hit:
                due_keys.append(key)

    launched = 0
    for host, ws_id in due_keys:
        meta, tm = _find_live_meta_and_tm(boss, host, ws_id)
        if meta is None or tm is None:
            with _LOCK:
                slot = _STORE.slots.get((host, ws_id))
                if slot is not None:
                    slot.dirty = False
            continue

        payload = shpool_mux.serialize_tab_manager_to_workspace(tm, meta)
        if payload is None:
            with _LOCK:
                slot = _STORE.slots.get((host, ws_id))
                if slot is not None:
                    slot.dirty = False
                    slot.first_dirty_at = 0.0
            continue

        sig = compute_payload_sig(payload)
        with _LOCK:
            slot = _slot_for_locked(host, ws_id)
            if slot.inflight:
                continue
            if sig == slot.last_saved_sig and slot.consecutive_failures == 0:
                slot.dirty = False
                slot.first_dirty_at = 0.0
                continue
            dispatch_dirty_at = slot.last_dirty_at
            slot.inflight = True
            slot.dirty = False
            slot.first_dirty_at = 0.0

        client_id = str(meta.get('client_id') or '')

        def _worker(h: str = host, p: dict[str, Any] = payload, cid: str = client_id) -> tuple[bool, dict[str, Any], str]:
            return shpool_mux.save_workspace(h, p, cid, timeout=4.0, batch_mode=True)

        def _on_done(
            res: tuple[bool, dict[str, Any], str] | None,
            exc: BaseException | None,
            h: str = host,
            wid: str = ws_id,
            s: str = sig,
            dda: float = dispatch_dirty_at,
        ) -> None:
            if exc is not None or res is None:
                _apply_save_result_on_main(boss, h, wid, s, False, {}, str(exc or 'save error'), dispatch_dirty_at=dda)
                return
            ok, data, err = res
            _apply_save_result_on_main(boss, h, wid, s, ok, data, err, dispatch_dirty_at=dda)

        mainthread.run_async(_worker, _on_done, name=f'kitty-mux-save-{ws_id}')
        launched += 1
    return launched


def flush_workspace_save(
    boss: Any,
    os_wid: int,
    *,
    session_name: str | None = None,
    timeout: float = 4.0,
) -> bool:
    """Synchronously serialize and save one workspace (used before detach / move / quit).

    Preserves any unrelated async ``slot.inflight`` flag (E-5c) and performs a
    single immediate retry on ``stale_rev`` so final detach/quit state is not lost.
    """
    if boss is None:
        return False
    from . import mux as shpool_mux

    meta = registry.get_os_window_workspace(os_wid, session_name=session_name)
    if not meta or meta.get('detached'):
        return False
    tm = (getattr(boss, 'os_window_map', None) or {}).get(os_wid)
    if tm is None:
        return False
    payload = shpool_mux.serialize_tab_manager_to_workspace(tm, meta)
    if payload is None:
        return False

    host = str(meta.get('host') or '')
    ws_id = str(meta.get('ws_id') or '')
    client_id = str(meta.get('client_id') or '')
    sig = compute_payload_sig(payload)
    with _LOCK:
        slot = _slot_for_locked(host, ws_id)
        if sig == slot.last_saved_sig and not slot.dirty and slot.consecutive_failures == 0:
            return True
        dispatch_dirty_at = slot.last_dirty_at
    ok, data, err = shpool_mux.save_workspace(host, payload, client_id, timeout=timeout, batch_mode=True)
    res = _apply_save_result_on_main(
        boss, host, ws_id, sig, ok, data, err, clear_inflight=False, dispatch_dirty_at=dispatch_dirty_at
    )
    if not res and err == 'stale_rev':
        # Local rev was updated from server response; re-serialize and retry once.
        meta2 = registry.get_os_window_workspace(os_wid, session_name=session_name)
        if meta2 and not meta2.get('detached'):
            payload2 = shpool_mux.serialize_tab_manager_to_workspace(tm, meta2)
            if payload2 is not None:
                sig2 = compute_payload_sig(payload2)
                ok2, data2, err2 = shpool_mux.save_workspace(
                    host, payload2, client_id, timeout=timeout, batch_mode=True
                )
                return _apply_save_result_on_main(
                    boss, host, ws_id, sig2, ok2, data2, err2, clear_inflight=False
                )
    return res


def flush_all_saves(boss: Any, *, timeout: float = 3.0) -> int:
    """Synchronously flush all attached workspaces concurrently within a single deadline (E-5c)."""
    if boss is None:
        return 0
    from . import mux as shpool_mux

    # Phase 1 (main thread): serialize all dirty / unsaved attached workspaces.
    jobs: list[tuple[int, str, str, str, str, dict[str, Any], str]] = []
    already_clean = 0
    for (os_wid, sname), meta in list(registry.all_workspaces().items()):
        if meta.get('detached'):
            continue
        tm = (getattr(boss, 'os_window_map', None) or {}).get(os_wid)
        if tm is None:
            continue
        payload = None
        with suppress(Exception):
            payload = shpool_mux.serialize_tab_manager_to_workspace(tm, meta)
        if payload is None:
            continue
        host = str(meta.get('host') or '')
        ws_id = str(meta.get('ws_id') or '')
        client_id = str(meta.get('client_id') or '')
        sig = compute_payload_sig(payload)
        with _LOCK:
            slot = _slot_for_locked(host, ws_id)
            if sig == slot.last_saved_sig and not slot.dirty and slot.consecutive_failures == 0:
                already_clean += 1
                continue
        jobs.append((os_wid, sname, host, ws_id, client_id, payload, sig))

    if not jobs:
        return already_clean

    # Phase 2 (bounded thread pool): run SSH saves concurrently under ONE shared deadline.
    deadline = time.monotonic() + max(0.5, float(timeout))
    flushed = already_clean
    stale_retries: list[tuple[int, str, str, str, str]] = []

    pool = ThreadPoolExecutor(max_workers=min(8, len(jobs)), thread_name_prefix='kitty-mux-flush')
    try:
        fut_map = {}
        for job in jobs:
            os_wid, sname, host, ws_id, client_id, payload, sig = job
            rem = max(0.5, deadline - time.monotonic())
            fut = pool.submit(
                shpool_mux.save_workspace, host, payload, client_id, timeout=rem, batch_mode=True
            )
            fut_map[fut] = job

        rem_wait = max(0.0, deadline - time.monotonic())
        done, _not_done = cf_wait(fut_map.keys(), timeout=rem_wait)
        for fut in done:
            os_wid, sname, host, ws_id, client_id, _payload, sig = fut_map[fut]
            try:
                ok, data, err = fut.result()
            except Exception as exc:
                ok, data, err = False, {}, str(exc)
            applied = _apply_save_result_on_main(
                boss, host, ws_id, sig, ok, data, err, clear_inflight=False
            )
            if applied:
                flushed += 1
            elif err == 'stale_rev':
                stale_retries.append((os_wid, sname, host, ws_id, client_id))

        # Optional single stale_rev retry if time remains before deadline.
        if stale_retries and time.monotonic() < deadline - 0.15:
            retry_map = {}
            for os_wid, sname, host, ws_id, client_id in stale_retries:
                meta2 = registry.get_os_window_workspace(os_wid, session_name=sname)
                tm2 = (getattr(boss, 'os_window_map', None) or {}).get(os_wid)
                if not meta2 or meta2.get('detached') or tm2 is None:
                    continue
                payload2 = None
                with suppress(Exception):
                    payload2 = shpool_mux.serialize_tab_manager_to_workspace(tm2, meta2)
                if payload2 is None:
                    continue
                sig2 = compute_payload_sig(payload2)
                rem2 = max(0.3, deadline - time.monotonic())
                fut2 = pool.submit(
                    shpool_mux.save_workspace, host, payload2, client_id, timeout=rem2, batch_mode=True
                )
                retry_map[fut2] = (host, ws_id, sig2)
            if retry_map:
                done2, _ = cf_wait(retry_map.keys(), timeout=max(0.0, deadline - time.monotonic()))
                for fut2 in done2:
                    host, ws_id, sig2 = retry_map[fut2]
                    try:
                        ok2, data2, err2 = fut2.result()
                    except Exception as exc:
                        ok2, data2, err2 = False, {}, str(exc)
                    if _apply_save_result_on_main(
                        boss, host, ws_id, sig2, ok2, data2, err2, clear_inflight=False
                    ):
                        flushed += 1
    finally:
        # Never block past the quit deadline waiting for hung SSH sockets.
        pool.shutdown(wait=False)
    return flushed


# --- Durable desired-set open-workspaces snapshot & auto-reattach ---

def _read_desired_open_workspaces() -> list[dict[str, Any]]:
    data = json_store.read_json(paths.open_workspaces_path())
    if not isinstance(data, dict):
        return []
    rows = data.get('workspaces')
    if not isinstance(rows, list):
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        host = str(row.get('host') or '').strip()
        ws_id = str(row.get('ws_id') or '').strip()
        if not host or not ws_id:
            continue
        out.append({
            'host': host,
            'ws_id': ws_id,
            'ws_name': str(row.get('ws_name') or ws_id).strip(),
            'os_window_group': int(row.get('os_window_group') or 0) if not isinstance(row.get('os_window_group'), bool) else 0,
        })
    return out


def _write_desired_open_workspaces(rows: list[dict[str, Any]]) -> None:
    json_store.atomic_write_json(
        paths.open_workspaces_path(),
        {'version': 1, 'workspaces': rows},
        indent=2,
    )


def load_startup_desired_set() -> int:
    """Synchronously seed ``pending_reattach`` from disk on Kitty startup (E-5a).

    Must be called from ``watcher.on_load`` BEFORE any register/unregister event
    can call ``save_desired_open_workspaces()``, so previously-open workspaces
    are never wiped before the 1.0 s auto-reattach timer fires.
    """
    with _LOCK:
        if _STORE.startup_loaded:
            return len(_STORE.pending_reattach)
        _STORE.startup_loaded = True
        rows = _read_desired_open_workspaces()
        for row in rows:
            key = _ws_key(row['host'], row['ws_id'])
            if registry.find_workspace(row['host'], row['ws_id']) is not None:
                continue
            if key not in _STORE.pending_reattach:
                _STORE.pending_reattach[key] = _ReattachEntry(
                    host=row['host'],
                    ws_id=row['ws_id'],
                    ws_name=row['ws_name'],
                    os_window_group=row['os_window_group'],
                )
        return len(_STORE.pending_reattach)


def save_desired_open_workspaces() -> list[dict[str, Any]]:
    """Persist the durable desired set = currently open attached workspaces UNION pending auto-reattach."""
    if registry.is_quitting():
        return []
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for (os_wid, _sname), meta in registry.all_workspaces().items():
        if meta.get('detached') and not meta.get('rebooted'):
            continue
        host = str(meta.get('host') or '').strip()
        ws_id = str(meta.get('ws_id') or '').strip()
        if not host or not ws_id or (host, ws_id) in seen:
            continue
        seen.add((host, ws_id))
        items.append({
            'host': host,
            'ws_id': ws_id,
            'ws_name': str(meta.get('ws_name') or ws_id),
            'os_window_group': int(os_wid),
        })
    with _LOCK:
        need_disk_union = not _STORE.startup_loaded and not _STORE.reattach_initialized
        for entry in _STORE.pending_reattach.values():
            key = (entry.host, entry.ws_id)
            if key in seen:
                continue
            seen.add(key)
            items.append({
                'host': entry.host,
                'ws_id': entry.ws_id,
                'ws_name': entry.ws_name,
                'os_window_group': entry.os_window_group,
            })
    if need_disk_union:
        # Defensive guard (E-5a): if called before startup load/reattach ran, preserve disk entries.
        for row in _read_desired_open_workspaces():
            key = (row['host'], row['ws_id'])
            if key in seen:
                continue
            seen.add(key)
            items.append(row)
    _write_desired_open_workspaces(items)
    return items


def begin_startup_auto_reattach(boss: Any) -> int:
    """Load the durable desired set into pending auto-reattach (WITHOUT deleting the file, P0-6)."""
    load_startup_desired_set()
    with _LOCK:
        if _STORE.reattach_initialized:
            return len(_STORE.pending_reattach)
        _STORE.reattach_initialized = True
    process_auto_reattach_tick(boss)
    with _LOCK:
        return len(_STORE.pending_reattach)


def clear_pending_reattach(host: str, ws_id: str, *, persist: bool = False) -> None:
    with _LOCK:
        _STORE.pending_reattach.pop(_ws_key(host, ws_id), None)
    if persist:
        save_desired_open_workspaces()


_drop_pending_reattach = clear_pending_reattach


def manifest_sessions(ws_data: Any) -> set[str]:
    """Return all non-empty pane session names referenced by a workspace manifest."""
    out: set[str] = set()
    if not isinstance(ws_data, dict):
        return out
    for tab in ws_data.get('tabs') or ():
        if not isinstance(tab, dict):
            continue
        for pane in tab.get('panes') or ():
            if not isinstance(pane, dict):
                continue
            sess = str(pane.get('shpool_session') or pane.get('session') or '').strip()
            if sess:
                out.add(sess)
    return out


def _record_group_os_wid_locked(group: int, os_wid: int) -> None:
    if group and group not in _STORE.reattach_group_os_wids:
        _STORE.reattach_group_os_wids[group] = int(os_wid)


def process_auto_reattach_tick(
    boss: Any,
    *,
    now: float | None = None,
    skip_prepare_hosts: set[str] | None = None,
) -> int:
    """Retry any pending auto-reattach workspaces whose backoff window has elapsed (P0-6).

    Never sends Wake-on-LAN packets (sleeping WoL hosts are skipped silently and stay
    preserved in `open-workspaces.json` for on-demand attach). Gives external plugins
    (via `prepare_host_before_resurrect`) a chance to refresh host auth once per host
    before claiming remote workspaces.
    """
    if boss is None:
        return 0
    from . import mux as shpool_mux
    from . import state as shpool_state

    with _LOCK:
        if not _STORE.pending_reattach:
            return 0

    live_by_ws, _live_by_sess = registry.collect_live_workspace_panes(boss)
    t_now = time.monotonic() if now is None else float(now)
    due_by_host: dict[str, list[_ReattachEntry]] = {}
    with _LOCK:
        for key, entry in list(_STORE.pending_reattach.items()):
            loc = registry.find_workspace(entry.host, entry.ws_id)
            if loc is not None:
                _record_group_os_wid_locked(entry.os_window_group, loc[0])
                _STORE.pending_reattach.pop(key, None)
                continue
            # Defer auto-reattach while Kitty-restored panes are already open on screen
            # or host membership recovery / another attach is in flight so we recover
            # restored tabs in place instead of spawning duplicates.
            if key in live_by_ws:
                _record_group_os_wid_locked(entry.os_window_group, live_by_ws[key])
                continue
            if registry.is_attaching(entry.host, entry.ws_id) or registry.is_host_recovering(entry.host):
                continue
            if entry.attempts >= REATTACH_MAX_ATTEMPTS:
                continue
            if entry.host in _STORE.reattach_preparing_hosts:
                continue
            if t_now >= entry.next_try_at:
                due_by_host.setdefault(entry.host, []).append(entry)

    if not due_by_host:
        return 0

    launched = 0
    client_id, owner_host = registry.get_client_identity()

    def _launch_entries(entries: list[_ReattachEntry]) -> int:
        cnt = 0
        for entry in entries:
            loc = registry.find_workspace(entry.host, entry.ws_id)
            if loc is not None:
                with _LOCK:
                    _record_group_os_wid_locked(entry.os_window_group, loc[0])
                _drop_pending_reattach(entry.host, entry.ws_id, persist=True)
                continue
            live_ow = registry.find_live_workspace_pane_os_wid(boss, entry.host, entry.ws_id)
            if live_ow is not None:
                with _LOCK:
                    _record_group_os_wid_locked(entry.os_window_group, live_ow)
                continue
            if registry.is_host_recovering(entry.host):
                continue
            if not registry.mark_attaching(entry.host, entry.ws_id):
                continue
            entry.attempts += 1
            idx = min(entry.attempts - 1, len(REATTACH_BACKOFF_SECS) - 1)
            entry.next_try_at = time.monotonic() + REATTACH_BACKOFF_SECS[idx]

            def _worker(
                h: str = entry.host,
                wid: str = entry.ws_id,
                cid: str = client_id,
                oh: str = owner_host,
            ) -> tuple[dict[str, Any] | None, str | None]:
                if not shpool_mux.is_local_host(h) and shpool_mux.is_wol_host(h) and not shpool_mux.is_wol_host_awake(h):
                    return (None, 'wol_asleep')
                return shpool_mux.claim_workspace(
                    h, wid, client_id=cid, owner_host=oh, timeout=8.0, allow_wake=False
                )

            def _on_done(
                res: tuple[dict[str, Any] | None, str | None] | None,
                exc: BaseException | None,
                ent: _ReattachEntry = entry,
            ) -> None:
                try:
                    if exc is not None or res is None:
                        ws_data, err = None, str(exc or 'auto-reattach error')
                    else:
                        ws_data, err = res

                    if ws_data is not None:
                        # Re-check in case user manually attached or restored panes are already present (P0-6)
                        if registry.find_workspace(ent.host, ent.ws_id) is not None:
                            _drop_pending_reattach(ent.host, ent.ws_id, persist=True)
                            return
                        live_ow = registry.find_live_workspace_pane_os_wid(
                            boss, ent.host, ent.ws_id, sessions=manifest_sessions(ws_data)
                        )
                        if live_ow is not None:
                            with _LOCK:
                                _record_group_os_wid_locked(ent.os_window_group, live_ow)
                            return
                        target_os_wid: int | None = None
                        claimed_startup_win = False
                        with _LOCK:
                            if ent.os_window_group and ent.os_window_group in _STORE.reattach_group_os_wids:
                                cand = _STORE.reattach_group_os_wids[ent.os_window_group]
                                if cand in (getattr(boss, 'os_window_map', None) or {}):
                                    target_os_wid = cand
                            elif not _STORE.reattach_reused_startup_win:
                                active_tm = getattr(boss, 'active_tab_manager', None)
                                if active_tm is not None:
                                    awid = getattr(active_tm, 'os_window_id', None)
                                    if awid is not None and awid not in _STORE.reattach_group_os_wids.values():
                                        target_os_wid = awid
                                        _STORE.reattach_reused_startup_win = True
                                        claimed_startup_win = True

                        missing_cwds = ws_data.get('_missing_cwds')
                        pause_missing = bool(
                            ws_data.get('_resurrecting')
                            and isinstance(missing_cwds, list)
                            and missing_cwds
                        )
                        if pause_missing:
                            new_owid = shpool_mux.open_rebooted_workspace_placeholder(
                                boss,
                                target_os_wid,
                                ent.host,
                                ws_data,
                                shpool_state,
                                client_id=client_id,
                                owner_host=owner_host,
                            )
                            if new_owid is None and claimed_startup_win:
                                with _LOCK:
                                    _STORE.reattach_reused_startup_win = False
                        elif target_os_wid is not None:
                            opened_ok = shpool_mux.open_workspace_in_os_window(
                                boss,
                                target_os_wid,
                                ent.host,
                                ws_data,
                                shpool_state,
                                client_id=client_id,
                                owner_host=owner_host,
                            )
                            new_owid = target_os_wid if opened_ok else None
                            if not opened_ok and claimed_startup_win:
                                with _LOCK:
                                    _STORE.reattach_reused_startup_win = False
                        else:
                            new_owid = shpool_mux.open_workspace_in_new_os_window(
                                boss,
                                ent.host,
                                ws_data,
                                shpool_state,
                                client_id=client_id,
                                owner_host=owner_host,
                            )
                        if new_owid is not None:
                            with _LOCK:
                                if ent.os_window_group:
                                    _STORE.reattach_group_os_wids[ent.os_window_group] = new_owid
                            _drop_pending_reattach(ent.host, ent.ws_id, persist=True)
                            with suppress(Exception):
                                shpool_state.sync_tab_bar_filter(boss)
                            if pause_missing and isinstance(missing_cwds, list) and missing_cwds:
                                from . import config as mux_config
                                disp_host = mux_config.display_host_alias(ent.host)
                                scope = 'local' if shpool_mux.is_local_host(ent.host) else 'remote'
                                plugins.notify(
                                    boss,
                                    f'Resurrect paused ({disp_host})',
                                    f'{len(missing_cwds)} saved dir(s) unavailable (e.g. {missing_cwds[0]}) — press Enter once {scope} auth/mounts are ready',
                                )
                        else:
                            if not ent.notified_failure:
                                ent.notified_failure = True
                                plugins.notify(
                                    boss,
                                    'Workspace auto-reattach',
                                    f'Failed to open {ent.host}:{ent.ws_name}; will retry',
                                )
                        return

                    err_str = str(err or '')
                    # Sleeping Wake-on-LAN host: defer silently without waking or spamming notifications.
                    if err_str == 'wol_asleep':
                        ent.attempts = REATTACH_MAX_ATTEMPTS
                        ent.notified_failure = True
                        return

                    # Permanent failure: remove from pending and desired set
                    if err_str == 'not_found' or err_str.startswith('invalid_manifest'):
                        _drop_pending_reattach(ent.host, ent.ws_id, persist=True)
                        plugins.notify(
                            boss,
                            'Workspace auto-reattach',
                            f'Skipped {ent.host}:{ent.ws_name}: {err_str}',
                        )
                        return

                    # Transient failure (network/VPN not up yet): keep in durable snapshot and retry!
                    if not ent.notified_failure:
                        ent.notified_failure = True
                        plugins.notify(
                            boss,
                            'Workspace auto-reattach',
                            f'Waiting for {ent.host}:{ent.ws_name} ({err_str or "unreachable"}); will retry',
                        )
                    elif ent.attempts >= REATTACH_MAX_ATTEMPTS:
                        plugins.notify(
                            boss,
                            'Workspace auto-reattach',
                            f'Could not reach {ent.host}:{ent.ws_name} after {ent.attempts} tries; attach manually when online',
                        )
                finally:
                    registry.clear_attaching(ent.host, ent.ws_id)

            mainthread.run_async(_worker, _on_done, name=f'kitty-mux-reattach-{entry.ws_id}')
            cnt += 1
        return cnt

    skip_prep = set(skip_prepare_hosts or ())
    for host, entries in due_by_host.items():
        if host in skip_prep:
            launched += _launch_entries(entries)
            continue
        with _LOCK:
            _STORE.reattach_preparing_hosts.add(host)

        sync_launched = [0]

        def _on_host_ready(ok_prep: bool, h: str = host, ents: list[_ReattachEntry] = entries, sl: list[int] = sync_launched) -> None:
            with _LOCK:
                _STORE.reattach_preparing_hosts.discard(h)
                still_pending = [
                    e for e in ents
                    if _ws_key(e.host, e.ws_id) in _STORE.pending_reattach
                ]
                if not ok_prep:
                    for e in _STORE.pending_reattach.values():
                        if e.host == h:
                            e.attempts = REATTACH_MAX_ATTEMPTS
                            e.notified_failure = True
                    return
            sl[0] += _launch_entries(still_pending)

        plugins.prepare_host_before_resurrect(boss, host, _on_host_ready)
        launched += sync_launched[0]

    return launched


def resume_host_auto_reattach(boss: Any, host: str, *, skip_prepare: bool = True) -> int:
    """Re-enable and trigger any paused startup auto-reattach workspaces for `host`."""
    h = (host or '').strip()
    if boss is None or not h:
        return 0
    resumed = 0
    with _LOCK:
        if h in _STORE.reattach_preparing_hosts:
            return 0
        for entry in _STORE.pending_reattach.values():
            if entry.host != h:
                continue
            if registry.find_workspace(entry.host, entry.ws_id) is not None:
                continue
            entry.attempts = 0
            entry.next_try_at = 0.0
            entry.notified_failure = False
            resumed += 1
    if resumed > 0:
        process_auto_reattach_tick(boss, skip_prepare_hosts=({h} if skip_prepare else None))
    return resumed


def pending_reattach_count() -> int:
    with _LOCK:
        return len(_STORE.pending_reattach)


def reset_for_tests() -> None:
    with _LOCK:
        _STORE.slots.clear()
        _STORE.pending_reattach.clear()
        _STORE.reattach_preparing_hosts.clear()
        _STORE.reattach_group_os_wids.clear()
        _STORE.reattach_reused_startup_win = False
        _STORE.startup_loaded = False
        _STORE.reattach_initialized = False
