"""Ensure ``kitty_mux`` imports resolve to this repository checkout.

Allows running the test suite from any checkout or worktree directory name
(not only ``.../kitty_mux``) without accidentally importing an installed copy
on ``sys.path``.
"""

from __future__ import annotations

import importlib.util
import os
import sys

REPO_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))


def ensure_local_kitty_mux() -> str:
    """Register ``REPO_DIR`` as the ``kitty_mux`` package in ``sys.modules``."""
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
