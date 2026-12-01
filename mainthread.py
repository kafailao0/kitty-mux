"""Single main-thread dispatcher (async + sync) for Kitty background work.

Background worker threads MUST NEVER access Kitty UI objects (`boss`, `tab`,
`window`, `user_vars`, `get_options`, `add_timer`, etc.). Instead:
  - Main-thread callers invoke `run_async(worker, on_done)`.
  - Background request threads (e.g. `ctl_server`) invoke `call_sync(fn, timeout)`
    with race-safe cancellation (`started` / `cancelled` flags).
  - Both share ONE queue and ONE 30 ms repeating Kitty timer preserved across
    `importlib.reload`.
  - Long-lived producers hold a named keepalive key via
    `set_keepalive(name, True/False)` (idempotent across reloads/events).
"""

from __future__ import annotations

from collections import deque
from contextlib import suppress
import sys
import threading
import time
from typing import Any, Callable, TypeVar

T = TypeVar('T')

_POLL_INTERVAL = 0.03
_STALE_TIMER_SECS = 1.5
_GIL_YIELD_SECS = 0.0005


class _SyncEntry:
    _is_sync_entry = True
    __slots__ = ('fn', 'event', 'started', 'cancelled', 'result', 'error')

    def __init__(self, fn: Callable[[], Any]) -> None:
        self.fn = fn
        self.event = threading.Event()
        self.started = False
        self.cancelled = False
        self.result: Any = None
        self.error: BaseException | None = None


class _MainThreadStore:
    """Process-lifetime dispatcher state preserved and migrated across `importlib.reload`."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.queue: deque[Any] = deque()
        self.inflight: int = 0
        self.keepalive: int = 0
        self.keepalive_keys: set[str] = set()
        self.timer_id: int | None = None
        self.timer_started_at: float = 0.0
        self.last_timer_tick: float = 0.0


def _migrate_store(prev: Any) -> _MainThreadStore:
    fresh = _MainThreadStore()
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


_STORE: _MainThreadStore = _migrate_store(globals().get('_STORE'))
_LOCK = _STORE.lock


def _log_error(msg: str) -> None:
    try:
        from kitty.utils import log_error
        log_error(msg)
    except Exception:
        sys.stderr.write(msg + '\n')


def _get_kitty_loop_hooks() -> tuple[Any, Any, Any]:
    try:
        from kitty.fast_data_types import add_timer, get_boss, remove_timer, wakeup_main_loop
        if get_boss() is None:
            return (None, None, None)
        return (add_timer, remove_timer, wakeup_main_loop)
    except Exception:
        return (None, None, None)


def _has_active_work_locked() -> bool:
    return (
        _STORE.inflight > 0
        or _STORE.keepalive > 0
        or bool(_STORE.keepalive_keys)
        or bool(_STORE.queue)
    )


def _stop_timer_if_idle_on_main() -> None:
    if threading.current_thread() is not threading.main_thread():
        return
    timer_to_stop: int | None = None
    with _LOCK:
        if not _has_active_work_locked() and _STORE.timer_id is not None:
            timer_to_stop = _STORE.timer_id
            _STORE.timer_id = None
    if timer_to_stop is not None:
        _, remove_timer, _ = _get_kitty_loop_hooks()
        if remove_timer is not None:
            with suppress(Exception):
                remove_timer(timer_to_stop)


def drain() -> int:
    """Execute all queued async callbacks and sync calls. Must run on the main thread."""
    items: list[Any] = []
    with _LOCK:
        while _STORE.queue:
            items.append(_STORE.queue.popleft())

    executed = 0
    for item in items:
        # E-6b: attribute check survives importlib.reload(mainthread) unlike isinstance(item, _SyncEntry).
        if getattr(item, '_is_sync_entry', False):
            with _LOCK:
                if item.cancelled:
                    continue
                item.started = True
            executed += 1
            try:
                item.result = item.fn()
            except Exception as exc:
                item.error = exc
            finally:
                item.event.set()
            continue

        try:
            cb, res, err = item
        except Exception as unpack_err:
            _log_error(f'kitty_mux.mainthread malformed queue item: {unpack_err}')
            continue
        executed += 1
        try:
            cb(res, err)
        except Exception as cb_err:
            _log_error(f'kitty_mux.mainthread callback error: {cb_err}')

    _stop_timer_if_idle_on_main()
    return executed


def _on_timer_tick() -> None:
    with _LOCK:
        _STORE.last_timer_tick = time.monotonic()
        has_work = _has_active_work_locked()
    executed = drain()
    if has_work or executed:
        # Kitty's C main_loop holds the Python GIL while idle in glfwWaitEvents.
        # Briefly yielding the GIL lets background threads (ctl_server, telemetry,
        # run_async workers, plugins) run without waiting for 2s periodic file I/O.
        time.sleep(_GIL_YIELD_SECS)
        if drain() > 0:
            time.sleep(_GIL_YIELD_SECS)


def _timer_callback(_tid: int) -> None:
    try:
        _on_timer_tick()
    except Exception as exc:
        _log_error(f'kitty_mux.mainthread timer error: {exc}')


def rebind_timer_on_main() -> None:
    """Re-register the active repeating timer with the current module's `_timer_callback`."""
    if threading.current_thread() is not threading.main_thread():
        return
    add_timer, remove_timer, _ = _get_kitty_loop_hooks()
    if add_timer is None:
        return
    old_tid: int | None = None
    need_new = False
    with _LOCK:
        old_tid = _STORE.timer_id
        _STORE.timer_id = None
        _STORE.timer_started_at = 0.0
        _STORE.last_timer_tick = 0.0
        need_new = _has_active_work_locked()
    if old_tid is not None and remove_timer is not None:
        with suppress(Exception):
            remove_timer(old_tid)
    if need_new:
        _ensure_timer_on_main_thread()


def _ensure_timer_on_main_thread() -> None:
    if threading.current_thread() is not threading.main_thread():
        return
    stale_tid: int | None = None
    now = time.monotonic()
    with _LOCK:
        if _STORE.timer_id is not None:
            ref_t = _STORE.last_timer_tick or _STORE.timer_started_at
            if ref_t > 0.0 and (now - ref_t) <= _STALE_TIMER_SECS:
                return
            stale_tid = _STORE.timer_id
            _STORE.timer_id = None
            _STORE.timer_started_at = 0.0
            _STORE.last_timer_tick = 0.0
    add_timer, remove_timer, _ = _get_kitty_loop_hooks()
    if stale_tid is not None and remove_timer is not None:
        with suppress(Exception):
            remove_timer(stale_tid)
    if add_timer is None:
        return
    tid = add_timer(_timer_callback, _POLL_INTERVAL, True)
    now_reg = time.monotonic()
    with _LOCK:
        if _STORE.timer_id is None:
            _STORE.timer_id = tid
            _STORE.timer_started_at = now_reg
            _STORE.last_timer_tick = now_reg
        else:
            if remove_timer is not None:
                with suppress(Exception):
                    remove_timer(tid)


def set_keepalive(key: str, active: bool) -> None:
    """Idempotently enable or disable a named keepalive on the drain timer."""
    k = str(key or '').strip()
    if not k:
        return
    need_main_stop = False
    with _LOCK:
        if active:
            _STORE.keepalive_keys.add(k)
        else:
            _STORE.keepalive_keys.discard(k)
            if not _has_active_work_locked() and _STORE.timer_id is not None:
                need_main_stop = True
    if active:
        _ensure_timer_on_main_thread()
    elif need_main_stop:
        if threading.current_thread() is threading.main_thread():
            _stop_timer_if_idle_on_main()
        else:
            call_on_main(_stop_timer_if_idle_on_main)


def acquire_keepalive() -> None:
    """Keep the main-thread drain timer active for background `call_on_main` producers."""
    with _LOCK:
        _STORE.keepalive += 1
    _ensure_timer_on_main_thread()


def release_keepalive() -> None:
    """Release a previously acquired keepalive reference (safe from any thread)."""
    need_main_stop = False
    with _LOCK:
        _STORE.keepalive = max(0, _STORE.keepalive - 1)
        if not _has_active_work_locked() and _STORE.timer_id is not None:
            need_main_stop = True
    if need_main_stop:
        if threading.current_thread() is threading.main_thread():
            _stop_timer_if_idle_on_main()
        else:
            call_on_main(_stop_timer_if_idle_on_main)


def call_on_main(fn: Callable[[], None]) -> None:
    """Schedule a zero-arg callable to run on Kitty's main thread (thread-safe)."""
    if threading.current_thread() is threading.main_thread():
        fn()
        return
    with _LOCK:
        _STORE.queue.append((lambda _r, _e: fn(), None, None))
    _, _, wakeup_main_loop = _get_kitty_loop_hooks()
    if wakeup_main_loop is not None:
        with suppress(Exception):
            wakeup_main_loop()


def call_sync(fn: Callable[[], T], timeout: float = 8.0) -> tuple[bool, T | None, BaseException | None]:
    """Execute ``fn()`` synchronously on Kitty's main thread from any thread.

    Race-safe cancellation:
      - If ``timeout`` expires BEFORE ``drain()`` starts ``fn``, marks the
        entry cancelled so a late drain skips it and returns
        ``(False, None, TimeoutError('main thread timed out'))``.
      - If ``drain()`` already started ``fn`` when ``timeout`` expires, waits
        for completion so the caller receives the real outcome of an op that
        actually ran.
    """
    if threading.current_thread() is threading.main_thread():
        try:
            return (True, fn(), None)
        except Exception as exc:
            return (False, None, exc)

    entry = _SyncEntry(fn)
    with _LOCK:
        _STORE.queue.append(entry)
    _, _, wakeup_main_loop = _get_kitty_loop_hooks()
    if wakeup_main_loop is not None:
        with suppress(Exception):
            wakeup_main_loop()

    wait_s = max(0.01, float(timeout))
    if not entry.event.wait(timeout=wait_s):
        already_started = False
        with _LOCK:
            if entry.started:
                already_started = True
            else:
                entry.cancelled = True
        if not already_started:
            return (False, None, TimeoutError('main thread timed out'))
        # Execution raced the timeout and is already running on the main thread:
        # wait for its actual completion rather than falsely reporting failure (capped so total <= 14 s).
        if not entry.event.wait(timeout=min(6.0, max(2.0, wait_s))):
            return (False, None, TimeoutError('main thread execution stalled'))

    if entry.error is not None:
        return (False, None, entry.error)
    return (True, entry.result, None)


def run_async(
    worker: Callable[[], T],
    on_done: Callable[[T | None, BaseException | None], None],
    *,
    name: str = 'kitty-mux-async',
) -> threading.Thread:
    """Run `worker()` on a daemon thread and invoke `on_done(result, err)` on the main thread."""
    with _LOCK:
        _STORE.inflight += 1
    _ensure_timer_on_main_thread()

    def _runner() -> None:
        res: Any = None
        err: BaseException | None = None
        try:
            res = worker()
        except Exception as exc:
            err = exc
        finally:
            with _LOCK:
                _STORE.inflight = max(0, _STORE.inflight - 1)
                _STORE.queue.append((on_done, res, err))
            _, _, wakeup_main_loop = _get_kitty_loop_hooks()
            if wakeup_main_loop is not None:
                with suppress(Exception):
                    wakeup_main_loop()

    t = threading.Thread(target=_runner, name=name, daemon=True)
    try:
        t.start()
    except Exception:
        with _LOCK:
            _STORE.inflight = max(0, _STORE.inflight - 1)
        _stop_timer_if_idle_on_main()
        raise
    return t


def pending_count() -> int:
    with _LOCK:
        return _STORE.inflight + len(_STORE.queue)


def active_timer_id() -> int | None:
    with _LOCK:
        return _STORE.timer_id


def reset_for_tests() -> None:
    with _LOCK:
        _STORE.queue.clear()
        _STORE.inflight = 0
        _STORE.keepalive = 0
        _STORE.keepalive_keys.clear()
        _STORE.timer_id = None
        _STORE.timer_started_at = 0.0
        _STORE.last_timer_tick = 0.0
