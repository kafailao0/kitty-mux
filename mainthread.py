"""Single main-thread async dispatcher for Kitty background work.

Background worker threads MUST NEVER access Kitty UI objects (`boss`, `tab`,
`window`, `user_vars`, `get_options`, `add_timer`, etc.). Instead:
  - Main-thread callers invoke `run_async(worker, on_done)`.
  - `worker()` runs on a daemon thread doing only subprocess / I/O work.
  - Results/errors are queued and delivered to `on_done(result, err)` on Kitty's
    main thread via a single shared timer preserved across module reloads.
  - Long-lived background subsystems (e.g. `ctl_server`) can hold a keepalive
    ref via `acquire_keepalive()` / `release_keepalive()` so `call_on_main()`
    deliveries run within 30ms instead of waiting for the 2s periodic tick.
"""

from __future__ import annotations

from collections import deque
from contextlib import suppress
import sys
import threading
from typing import Any, Callable, TypeVar

T = TypeVar('T')

_POLL_INTERVAL = 0.03


class _MainThreadStore:
    """Process-lifetime dispatcher state preserved across `importlib.reload`."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.queue: deque[tuple[Callable[[Any, BaseException | None], None], Any, BaseException | None]] = deque()
        self.inflight: int = 0
        self.keepalive: int = 0
        self.timer_id: int | None = None


_STORE: _MainThreadStore = globals().get('_STORE') or _MainThreadStore()
_LOCK = _STORE.lock


def _log_error(msg: str) -> None:
    try:
        from kitty.utils import log_error
        log_error(msg)
    except Exception:
        sys.stderr.write(msg + '\n')


def _get_kitty_loop_hooks() -> tuple[Any, Any, Any]:
    try:
        from kitty.fast_data_types import add_timer, remove_timer, wakeup_main_loop
        return (add_timer, remove_timer, wakeup_main_loop)
    except Exception:
        return (None, None, None)


def drain() -> int:
    """Execute all queued main-thread callbacks. Must be called on the main thread."""
    items: list[tuple[Callable[[Any, BaseException | None], None], Any, BaseException | None]] = []
    with _LOCK:
        while _STORE.queue:
            items.append(_STORE.queue.popleft())

    for cb, res, err in items:
        try:
            cb(res, err)
        except Exception as cb_err:
            _log_error(f'kitty_mux.mainthread callback error: {cb_err}')

    # Stop the polling timer when nothing is in flight, queued, or keeping it alive.
    timer_to_stop: int | None = None
    with _LOCK:
        if _STORE.inflight <= 0 and _STORE.keepalive <= 0 and not _STORE.queue and _STORE.timer_id is not None:
            timer_to_stop = _STORE.timer_id
            _STORE.timer_id = None
    if timer_to_stop is not None:
        _, remove_timer, _ = _get_kitty_loop_hooks()
        if remove_timer is not None:
            with suppress(Exception):
                remove_timer(timer_to_stop)
    return len(items)


def _timer_callback(_tid: int) -> None:
    drain()


def _ensure_timer_on_main_thread() -> None:
    if threading.current_thread() is not threading.main_thread():
        return
    with _LOCK:
        if _STORE.timer_id is not None:
            return
    add_timer, remove_timer, _ = _get_kitty_loop_hooks()
    if add_timer is None:
        return
    tid = add_timer(_timer_callback, _POLL_INTERVAL, True)
    with _LOCK:
        if _STORE.timer_id is None:
            _STORE.timer_id = tid
        else:
            if remove_timer is not None:
                with suppress(Exception):
                    remove_timer(tid)


def acquire_keepalive() -> None:
    """Keep the main-thread drain timer active for background `call_on_main` producers."""
    with _LOCK:
        _STORE.keepalive += 1
    _ensure_timer_on_main_thread()


def release_keepalive() -> None:
    """Release a previously acquired keepalive reference."""
    timer_to_stop: int | None = None
    with _LOCK:
        _STORE.keepalive = max(0, _STORE.keepalive - 1)
        if _STORE.inflight <= 0 and _STORE.keepalive <= 0 and not _STORE.queue and _STORE.timer_id is not None:
            timer_to_stop = _STORE.timer_id
            _STORE.timer_id = None
    if timer_to_stop is not None and threading.current_thread() is threading.main_thread():
        _, remove_timer, _ = _get_kitty_loop_hooks()
        if remove_timer is not None:
            with suppress(Exception):
                remove_timer(timer_to_stop)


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


def run_async(
    worker: Callable[[], T],
    on_done: Callable[[T | None, BaseException | None], None],
    *,
    name: str = 'kitty-mux-async',
) -> threading.Thread:
    """Run `worker()` on a daemon thread and invoke `on_done(result, err)` on the main thread.

    Must be called from Kitty's main thread so the drain timer can be armed safely.
    """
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
        raise
    return t


def pending_count() -> int:
    """Return number of in-flight workers + queued callbacks (for diagnostics/tests)."""
    with _LOCK:
        return _STORE.inflight + len(_STORE.queue)


def active_timer_id() -> int | None:
    with _LOCK:
        return _STORE.timer_id


def reset_for_tests() -> None:
    """Clear internal state for unit tests."""
    with _LOCK:
        _STORE.queue.clear()
        _STORE.inflight = 0
        _STORE.keepalive = 0
        _STORE.timer_id = None
