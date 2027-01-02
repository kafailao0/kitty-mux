"""Thin Kitty kitten entrypoint shim for kitty-mux (S-1).

Kitty compiles and executes kitten entrypoint files on every keypress; keeping
this file tiny (~75 lines) and delegating to pre-imported ``kitty_mux.actions_*``
modules via ``ACTION_HANDLERS`` avoids re-compiling 2800 lines per keypress while
preserving the ``kitty_mux/kitten.py`` entrypoint path verbatim.
"""

from __future__ import annotations

import os
import sys
from typing import Any

from kittens.tui.handler import result_handler
from kitty.boss import Boss
from kitty.constants import config_dir
from kitty.utils import log_error

_PKG_PARENT = (
    os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    if '__file__' in globals()
    else config_dir
)
if _PKG_PARENT not in sys.path:
    sys.path.insert(0, _PKG_PARENT)

from kitty_mux import actions_admin
from kitty_mux import actions_agent
from kitty_mux import actions_nav
from kitty_mux import actions_transfer
from kitty_mux import actions_workspace
from kitty_mux import plugins as mux_plugins


_ACTION_MODULES = (
    actions_admin,
    actions_agent,
    actions_nav,
    actions_transfer,
    actions_workspace,
)


def _build_action_handlers() -> dict[str, Any]:
    handlers: dict[str, Any] = {}
    for mod in _ACTION_MODULES:
        handlers.update(mod.HANDLERS)
    return handlers


ACTION_HANDLERS: dict[str, Any] = _build_action_handlers()


def _lookup_action_handler(action: str) -> Any:
    for mod in _ACTION_MODULES:
        fn = mod.HANDLERS.get(action)
        if fn is not None:
            return fn
    return ACTION_HANDLERS.get(action)


def dispatch_action(args: list[str], target_window_id: int, boss: Any) -> bool:
    """Dispatch a kitten action by name; returns True if handled."""
    action = args[1] if len(args) > 1 else 'vsplit'
    window = boss.window_id_map.get(target_window_id) or boss.active_window
    tab = getattr(boss, 'active_tab', None)

    handler = _lookup_action_handler(action)
    if handler is not None:
        handler(args, target_window_id, boss, window, tab)
        return True

    if mux_plugins.dispatch_action(action, args, target_window_id, boss):
        return True

    log_error(f'kitty_mux: unknown action {action!r}')
    return False


def main(args: list[str]) -> str:
    return ''


@result_handler(no_ui=True)
def handle_result(args: list[str], answer: str, target_window_id: int, boss: Boss) -> None:
    dispatch_action(args, target_window_id, boss)
