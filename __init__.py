"""kitty-mux: full tmux-grade terminal workbench & workspace multiplexer for Kitty."""

from __future__ import annotations

from . import config, mux, plugins, state, tab_bar_helper
from .state import (
    LOCAL_HOST_ALIAS,
    detect_remote_context,
    feed_ws_owners,
    get_os_window_workspace,
    is_local_host,
    save_open_workspaces_snapshot,
)
from .tab_bar_helper import get_workspace_chip_info, is_workspace_session_name

__all__ = [
    'config',
    'mux',
    'plugins',
    'state',
    'tab_bar_helper',
    'LOCAL_HOST_ALIAS',
    'detect_remote_context',
    'feed_ws_owners',
    'get_os_window_workspace',
    'is_local_host',
    'save_open_workspaces_snapshot',
    'get_workspace_chip_info',
    'is_workspace_session_name',
]
