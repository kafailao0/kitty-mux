"""Single main-thread async dispatcher for Kitty background work.

Background worker threads MUST NEVER access Kitty UI objects (`boss`, `tab`,
`window`, `user_vars`, `get_options`, `add_timer`, etc.). Instead:
  - Main-thread callers invoke `run_async(worker, on_done)`.
  - `worker()` runs on a daemon thread doing only subprocess / I/O work.
  - Results/errors are queued and delivered to `on_done(result, err)` on Kitty's
    main thread via a single shared timer (auto-stopped when idle).
"""

from __future__ import annotations

from collections import deque
from contextlib import suppress
import sys
import threading
from typing import Any, Callable, TypeVar

T = TypeVar('T')

_LOCK = threading.Lock()
_QUEUE: deque[tuple[Callable[[Any, BaseException | None], None], Any, BaseException | None]] = deque()
_INFLIGHT = 0
_TIMER_ID: int | None = None
_POLL_INTERVAL = 0.05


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
    global _TIMER_ID
    items: list[tuple[Callable[[Any, BaseException | None], None], Any, BaseException | None]] = []
    with _LOCK:
        while _QUEUE:
            items.append(_QUEUE.popleft())

    for cb, res, err in items:
        try:
            cb(res, err)
        except Exception as cb_err:
            _log_error(f'kitty_mux.mainthread callback error: {cb_err}')

    # Stop the polling timer when nothing is in flight or queued.
    timer_to_stop: int | None = None
    with _LOCK:
        if _INFLIGHT <= 0 and not _QUEUE and _TIMER_ID is not None:
            timer_to_stop = _TIMER_ID
            _TIMER_ID = None
    if timer_to_stop is not None:
        _, remove_timer, _ = _get_kitty_loop_hooks()
        if remove_timer is not None:
            with suppress(Exception):
                remove_timer(timer_to_stop)
    return len(items)


def _timer_callback(_tid: int) -> None:
    drain()


def _ensure_timer_on_main_thread() -> None:
    global _TIMER_ID
    if threading.current_thread() is not threading.main_thread():
        return
    with _LOCK:
        if _TIMER_ID is not None:
            return
    add_timer, _, _ = _get_kitty_loop_hooks()
    if add_timer is None:
        return
    tid = add_timer(_timer_callback, _POLL_INTERVAL, True)
    with _LOCK:
        if _TIMER_ID is None:
            _TIMER_ID = tid
        else:
            # Another caller raced (impossible on main thread, guard anyway)
            _, remove_timer, _ = _get_kitty_loop_hooks()
            if remove_timer is not None:
                with suppress(Exception):
                    remove_timer(tid)


def call_on_main(fn: Callable[[], None]) -> None:
    """Schedule a zero-arg callable to run on Kitty's main thread (thread-safe)."""
    if threading.current_thread() is threading.main_thread():
        fn()
        return
    with _LOCK:
        _QUEUE.append((lambda _r, _e: fn(), None, None))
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
    global _INFLIGHT
    with _LOCK:
        _INFLIGHT += 1
    _ensure_timer_on_main_thread()

    def _runner() -> None:
        global _INFLIGHT
        res: Any = None
        err: BaseException | None = None
        try:
            res = worker()
        except Exception as exc:
            err = exc
        finally:
            with _LOCK:
                _INFLIGHT = max(0, _INFLIGHT - 1)
                _QUEUE.append((on_done, res, err))
            _, _, wakeup_main_loop = _get_kitty_loop_hooks()
            if wakeup_main_loop is not None:
                with suppress(Exception):
                    wakeup_main_loop()

    t = threading.Thread(target=_runner, name=name, daemon=True)
    t.start()
    return t


def pending_count() -> int:
    """Return number of in-flight workers + queued callbacks (for diagnostics/tests)."""
    with _LOCK:
        return _INFLIGHT + len(_QUEUE)


def reset_for_tests() -> None:
    """Clear internal state for unit tests."""
    global _INFLIGHT, _TIMER_ID
    with _LOCK:
        _QUEUE.clear()
        _INFLIGHT = 0
        _TIMER_ID = None
