"""Canonical schema and remote-script generators for durable kitty-mux pane user_vars.

Single source of truth imported by ``ssh.py``, ``telemetry.py``, and ``watcher.py``.
Standalone ``kmux_ctl.py`` mirrors ``PERSISTED_PANE_VARS`` with zero non-stdlib
imports for remote deployment; parity is enforced by unit tests.
"""

from __future__ import annotations

import base64
import json
from typing import Any

# Manifest/tab-owned identity vars: replayed if present in pane-vars,
# NEVER wiped when absent from pane-vars during attach or SSH reconnect.
STRUCTURAL_PANE_VARS: tuple[str, ...] = (
    'pin_icon',
    'tab_name',
)

# Dynamic app-owned vars: replayed if present in pane-vars,
# explicitly cleared when absent on reconnect/reattach so stale alerts never stick.
RUNTIME_PANE_VARS: tuple[str, ...] = (
    'pin_badge',
    'tab_badge',
    'notify_priority',
    'notify_suppress',
    'notify_always',
)

# All durable server-side persisted pane vars (ordered tuple + fast lookup frozensets).
PERSISTED_PANE_VARS: tuple[str, ...] = STRUCTURAL_PANE_VARS + RUNTIME_PANE_VARS
STRUCTURAL_PANE_VARS_SET: frozenset[str] = frozenset(STRUCTURAL_PANE_VARS)
RUNTIME_PANE_VARS_SET: frozenset[str] = frozenset(RUNTIME_PANE_VARS)
PERSISTED_PANE_VARS_SET: frozenset[str] = frozenset(PERSISTED_PANE_VARS)


def filter_persisted_updates(updates: dict[str, Any] | None) -> dict[str, str]:
    """Return a clean `{key: str_value}` subset containing only persisted pane-var keys."""
    if not isinstance(updates, dict):
        return {}
    out: dict[str, str] = {}
    for raw_k, raw_v in updates.items():
        if raw_k is None:
            continue
        k = str(raw_k).strip()
        if k in PERSISTED_PANE_VARS_SET:
            out[k] = '' if raw_v is None else str(raw_v)
    return out


def build_remote_replay_py(
    *,
    persisted_vars: tuple[str, ...] = PERSISTED_PANE_VARS,
    preserve_vars: tuple[str, ...] = STRUCTURAL_PANE_VARS,
) -> str:
    """Build a single-quote-free Python snippet to replay pane-vars via ST-terminated OSC 1337.

    Intended to be embedded as:
      ``python3 -c '<snippet>' "$PV_FILE" "${KMUX_IS_RECONNECT:-0}"``

    Replays every persisted var present as a non-empty string, and emits explicit empty
    clears for absent vars EXCEPT those in ``preserve_vars`` (structural identity vars).
    """
    ok_lit = json.dumps(list(persisted_vars), separators=(',', ':'))
    preserve_lit = json.dumps(list(preserve_vars), separators=(',', ':'))
    return (
        'import base64,json,os,sys\n'
        f'ok={ok_lit}\n'
        f'preserve=set({preserve_lit})\n'
        'p=sys.argv[1]\n'
        'd={}\n'
        'if os.path.isfile(p):\n'
        ' try:\n'
        '  with open(p,encoding="utf-8") as f:\n'
        '   raw=json.load(f)\n'
        '  if isinstance(raw,dict): d=raw\n'
        ' except Exception: pass\n'
        'esc,st=chr(27),chr(27)+chr(92)\n'
        'out=[]\n'
        'for k in ok:\n'
        ' v=d.get(k)\n'
        ' if isinstance(v,str) and v: out.append(f"{esc}]1337;SetUserVar={k}={base64.b64encode(v.encode()).decode()}{st}")\n'
        ' elif k not in preserve: out.append(f"{esc}]1337;SetUserVar={k}={st}")\n'
        'sys.stdout.write("".join(out)); sys.stdout.flush()'
    )


def build_remote_persist_py(
    *,
    persisted_vars: tuple[str, ...] = PERSISTED_PANE_VARS,
) -> str:
    """Build Python snippet that atomically updates `~/.local/state/kitty-mux/pane-vars/<session>.json`.

    Invoked on remote hosts via base64 wrapper:
      ``python3 -c "import base64,sys; exec(base64.b64decode(sys.argv[1]))" <b64> <session> <updates_json>``
    """
    ok_lit = json.dumps(list(persisted_vars), separators=(',', ':'))
    return (
        'import fcntl, json, os, re, sys\n'
        f'ok = set({ok_lit})\n'
        'sess = sys.argv[2].strip()\n'
        'updates = json.loads(sys.argv[3])\n'
        'if not sess or sess.isdigit() or not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.@:-]{0,127}$", sess) or not isinstance(updates, dict):\n'
        '    sys.exit(0)\n'
        'pdir = os.path.expanduser((os.environ.get("KITTY_MUX_PANE_VARS_DIR") or "").strip() or "~/.local/state/kitty-mux/pane-vars")\n'
        'os.makedirs(pdir, mode=0o700, exist_ok=True)\n'
        'try:\n'
        '    os.chmod(pdir, 0o700)\n'
        'except OSError:\n'
        '    pass\n'
        'lock_path = os.path.join(pdir, ".lock")\n'
        'target_path = os.path.join(pdir, f"{sess}.json")\n'
        'with open(lock_path, "a+", encoding="utf-8") as lf:\n'
        '    fcntl.flock(lf.fileno(), fcntl.LOCK_EX)\n'
        '    cur = {}\n'
        '    if os.path.isfile(target_path):\n'
        '        try:\n'
        '            with open(target_path, encoding="utf-8") as f:\n'
        '                raw = json.load(f)\n'
        '            if isinstance(raw, dict):\n'
        '                cur = {str(k): str(v) for k, v in raw.items() if k in ok and isinstance(v, str) and v}\n'
        '        except Exception:\n'
        '            pass\n'
        '    for k, v in updates.items():\n'
        '        if k not in ok:\n'
        '            continue\n'
        '        s = "" if v is None else str(v)\n'
        '        if s:\n'
        '            cur[k] = s\n'
        '        else:\n'
        '            cur.pop(k, None)\n'
        '    if cur:\n'
        '        tmp = f"{target_path}.{os.getpid()}.tmp"\n'
        '        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)\n'
        '        try:\n'
        '            with os.fdopen(fd, "w", encoding="utf-8") as tf:\n'
        '                json.dump(cur, tf, separators=(",", ":"))\n'
        '            os.replace(tmp, target_path)\n'
        '        except Exception:\n'
        '            try:\n'
        '                os.unlink(tmp)\n'
        '            except OSError:\n'
        '                pass\n'
        '            raise\n'
        '    else:\n'
        '        try:\n'
        '            os.unlink(target_path)\n'
        '        except OSError:\n'
        '            pass\n'
    )


def build_remote_persist_py_b64(
    *,
    persisted_vars: tuple[str, ...] = PERSISTED_PANE_VARS,
) -> str:
    """Return ASCII base64 encoding of ``build_remote_persist_py`` for one-shot SSH execution."""
    return base64.b64encode(
        build_remote_persist_py(persisted_vars=persisted_vars).encode('utf-8')
    ).decode('ascii')
