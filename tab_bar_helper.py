"""Composable tab-bar helpers for kitty-mux.

Any custom Kitty `tab_bar.py` can import these helpers to render a far-left
workspace chip and hide opaque `ws_<id>_p<N>` session names in tab pills.
"""

from __future__ import annotations

import re
from typing import Any

from . import state

_WS_SESSION_RE = re.compile(r'^ws_[0-9a-f]{4,12}_p\d+$')


def is_workspace_session_name(name: str | None) -> bool:
    return bool(name and _WS_SESSION_RE.match(name.strip()))


def get_workspace_chip_info(
    os_window_id: int | None,
    active_win: Any = None,
    active_ctx: dict[str, str | None] | None = None,
) -> dict[str, Any]:
    """Return structured chip metadata for a Kitty OS window.

    Keys:
      - is_workspace: bool
      - host: str | None
      - ws_id: str | None
      - ws_name: str | None
      - detached: bool
      - taken_over_by: str
      - label: str  (e.g. 'devbox:main', 'devbox:main (detached)', 'local')
    """
    ws_meta = state.get_os_window_workspace(os_window_id)
    if ws_meta:
        host = ws_meta['host']
        ws_name = ws_meta.get('ws_name') or ws_meta['ws_id']
        detached = bool(ws_meta.get('detached'))
        label = f'{host}:{ws_name} (detached)' if detached else f'{host}:{ws_name}'
        return {
            'is_workspace': True,
            'host': host,
            'ws_id': ws_meta['ws_id'],
            'ws_name': ws_name,
            'detached': detached,
            'taken_over_by': ws_meta.get('taken_over_by') or '',
            'label': label,
        }

    ctx = active_ctx if active_ctx is not None else state.detect_remote_context(active_win)
    host = ctx.get('host') if ctx else None
    sess = ctx.get('session') if ctx else None
    uv = getattr(active_win, 'user_vars', None) or {}
    uv_ws_id = (uv.get('shpool_ws_id') or '').strip()
    uv_ws_name = (uv.get('shpool_ws_name') or '').strip()
    if host and (uv_ws_id or uv_ws_name):
        ws_label = uv_ws_name or uv_ws_id
        detached = uv.get('shpool_reattach_placeholder') == '1'
        return {
            'is_workspace': True,
            'host': host,
            'ws_id': uv_ws_id or None,
            'ws_name': ws_label,
            'detached': detached,
            'taken_over_by': '',
            'label': f'{host}:{ws_label} (detached)' if detached else f'{host}:{ws_label}',
        }
    if host:
        label = f'{host}:{sess}' if (sess and not is_workspace_session_name(sess)) else host
        return {
            'is_workspace': False,
            'host': host,
            'ws_id': None,
            'ws_name': None,
            'detached': False,
            'taken_over_by': '',
            'label': label,
        }

    return {
        'is_workspace': False,
        'host': None,
        'ws_id': None,
        'ws_name': None,
        'detached': False,
        'taken_over_by': '',
        'label': 'local',
    }
