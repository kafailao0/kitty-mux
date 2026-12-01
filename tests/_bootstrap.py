"""Ensure ``kitty_mux`` imports resolve to this checkout and all state is hermetic.

1. Redirects ``KITTY_MUX_STATE_DIR`` and ``KITTY_MUX_WORKSPACES_DIR`` to a fresh
   temporary directory BEFORE any ``kitty_mux`` module is imported, so tests
   never read or mutate the user's live ``~/.local/state/kitty`` files.
2. Registers ``REPO_DIR`` as the ``kitty_mux`` package in ``sys.modules`` so
   running tests from any checkout/worktree name always exercises local code.
"""

from __future__ import annotations

import atexit
import importlib.util
import os
import shutil
import sys
import tempfile

REPO_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))

_TEST_ROOT_DIR: str | None = None
TEST_STATE_DIR: str = ''
TEST_WORKSPACES_DIR: str = ''


def _init_hermetic_env() -> None:
    global _TEST_ROOT_DIR, TEST_STATE_DIR, TEST_WORKSPACES_DIR
    if _TEST_ROOT_DIR is not None:
        return
    root = tempfile.mkdtemp(prefix='kitty-mux-test-')
    state_d = os.path.join(root, 'state')
    ws_d = os.path.join(root, 'workspaces')
    cfg_f = os.path.join(root, 'kitty_mux.toml')
    os.makedirs(state_d, mode=0o700, exist_ok=True)
    os.makedirs(ws_d, mode=0o700, exist_ok=True)
    os.environ['KITTY_MUX_STATE_DIR'] = state_d
    os.environ['KITTY_MUX_WORKSPACES_DIR'] = ws_d
    os.environ['KITTY_MUX_CONFIG'] = cfg_f
    _TEST_ROOT_DIR = root
    TEST_STATE_DIR = state_d
    TEST_WORKSPACES_DIR = ws_d
    atexit.register(shutil.rmtree, root, True)


def ensure_local_kitty_mux() -> str:
    """Register ``REPO_DIR`` as the ``kitty_mux`` package in ``sys.modules``."""
    _init_hermetic_env()
    existing = sys.modules.get('kitty_mux')
    existing_file = getattr(existing, '__file__', '') if existing is not None else ''
    expected_init = os.path.join(REPO_DIR, '__init__.py')
    if existing is None or os.path.realpath(existing_file) != os.path.realpath(expected_init):
        for key in [k for k in sys.modules if k == 'kitty_mux' or k.startswith('kitty_mux.')]:
            sys.modules.pop(key, None)
        spec = importlib.util.spec_from_file_location(
            'kitty_mux',
            expected_init,
            submodule_search_locations=[REPO_DIR],
        )
        if spec is None or spec.loader is None:
            raise RuntimeError(f'Could not create module spec for {expected_init}')
        pkg = importlib.util.module_from_spec(spec)
        sys.modules['kitty_mux'] = pkg
        spec.loader.exec_module(pkg)
    return REPO_DIR


ensure_local_kitty_mux()
