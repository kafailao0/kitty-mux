#!/usr/bin/env python3
"""Unified Antigravity CLI (`agy`) lifecycle hook for Kitty (+ shpool) and tmux.

Maps agent lifecycle events (PreInvocation, PreToolUse, PostToolUse, Stop) to:
- Kitty: OSC 1337 SetUserVar=agent_status (running|idle|needs_input|done|error)
  + OSC 99 desktop notifications with o=unfocused (only notifies when unfocused).
- tmux (when $TMUX_PANE is set): pane & window @agent_status options + status refresh.

Features:
- Ignores nested SDK/agent runs (ANTIGRAVITY_AGENT, ANTIGRAVITY_SOURCE_METADATA, antigravity-sdk).
- Filters subagent PreInvocation / PostToolUse / Stop while still alerting on subagent ask_* tools.
- Distinguishes error, cancel/interrupt, and active blocking background work (fullyIdle).
- Resolves the owning PTY reliably even from detached hook runners via KITTY_TTY, /dev/tty, or PPID walk.
"""

from __future__ import annotations

import base64
from contextlib import suppress
import json
import os
import re
import subprocess
import sys
from typing import Any

INTERACTIVE_TOOLS = frozenset({
    'ask_question',
    'ask_permission',
    'ask_custom_permission',
})


def _is_nested_agent(payload: dict[str, Any]) -> bool:
    if os.environ.get('ANTIGRAVITY_AGENT') == '1' or os.environ.get('ANTIGRAVITY_SOURCE_METADATA'):
        return True
    for key in ('artifactDirectoryPath', 'transcriptPath'):
        path = str(payload.get(key) or '')
        if '/.gemini/antigravity-sdk/' in path:
            return True
    return False


def _is_subagent(payload: dict[str, Any]) -> bool:
    if payload.get('isSubagent'):
        return True
    conv_id = str(payload.get('conversationId') or '')
    root_id = str(payload.get('rootConversationId') or os.environ.get('ANTIGRAVITY_ROOT_CONVERSATION_ID') or '')
    parent_id = str(payload.get('parentConversationId') or os.environ.get('ANTIGRAVITY_PARENT_CONVERSATION_ID') or '')
    if parent_id and (not conv_id or parent_id != conv_id):
        return True
    return bool(conv_id and root_id and conv_id != root_id)


def _has_blocking_background_work(payload: dict[str, Any]) -> bool:
    """Return True if non-daemon background tasks or subagents appear active (P1-3)."""
    if payload.get('fullyIdle') is True:
        return False
    for key in ('blockingBackgroundTasks', 'activeBackgroundTasks', 'activeSubagents', 'pendingSubagents'):
        val = payload.get(key)
        if isinstance(val, bool):
            if val:
                return True
        elif isinstance(val, int) and val > 0:
            return True
        elif isinstance(val, (list, dict)) and len(val) > 0:
            return True
    if payload.get('backgroundWorkActive') is True:
        return True
    return False


def _is_kitty_context() -> bool:
    return bool(
        os.environ.get('KITTY_WINDOW_ID')
        or os.environ.get('KITTY_PID')
        or os.environ.get('KITTY_TTY')
        or os.environ.get('SHPOOL_SESSION_NAME')
        or os.environ.get('TERM') == 'xterm-kitty'
    )


def _open_tty_fd(path: str) -> int | None:
    if not path or not path.startswith('/dev/'):
        return None
    try:
        return os.open(path, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError:
        return None


def _find_ancestor_tty() -> str:
    """Walk parent PIDs to discover the owning PTY device when /dev/tty is detached."""
    pid = os.getppid()
    seen: set[int] = set()

    if sys.platform.startswith('linux'):
        for _ in range(10):
            if pid <= 1 or pid in seen:
                break
            seen.add(pid)
            for fd_num in ('1', '0', '2'):
                with suppress(OSError):
                    target = os.readlink(f'/proc/{pid}/fd/{fd_num}')
                    if target.startswith('/dev/pts/'):
                        return target
            try:
                with open(f'/proc/{pid}/stat', encoding='utf-8') as f:
                    stat_txt = f.read()
                rparen = stat_txt.rfind(')')
                if rparen < 0:
                    break
                fields = stat_txt[rparen + 2:].split()
                pid = int(fields[1]) if len(fields) > 1 else 0
            except Exception:
                break
        return ''

    if sys.platform == 'darwin':
        for _ in range(10):
            if pid <= 1 or pid in seen:
                break
            seen.add(pid)
            try:
                res = subprocess.run(
                    ['/bin/ps', '-o', 'ppid=,tty=', '-p', str(pid)],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=0.5,
                    check=False,
                )
                line = res.stdout.strip()
                if not line:
                    break
                parts = line.split()
                if len(parts) >= 2:
                    ppid = int(parts[0])
                    tty_name = parts[1]
                    if tty_name and tty_name not in ('?', '??'):
                        cand = tty_name if tty_name.startswith('/dev/') else f'/dev/{tty_name}'
                        if os.path.exists(cand):
                            return cand
                    pid = ppid
                else:
                    break
            except Exception:
                break
    return ''


def _write_kitty_seq(data: bytes) -> bool:
    candidates: list[str] = []
    env_tty = os.environ.get('KITTY_TTY', '').strip()
    if env_tty and env_tty != 'not a tty':
        candidates.append(env_tty)
    candidates.append('/dev/tty')

    for path in candidates:
        fd = _open_tty_fd(path)
        if fd is not None:
            try:
                os.write(fd, data)
                return True
            except OSError:
                pass
            finally:
                with suppress(OSError):
                    os.close(fd)

    ancestor_tty = _find_ancestor_tty()
    if ancestor_tty:
        fd = _open_tty_fd(ancestor_tty)
        if fd is not None:
            try:
                os.write(fd, data)
                return True
            except OSError:
                pass
            finally:
                with suppress(OSError):
                    os.close(fd)
    return False


def _sanitize_osc_text(text: str, max_len: int = 80) -> str:
    clean = re.sub(r'[\x00-\x1f\x7f]+', ' ', text or '').strip()
    return clean[:max_len]


def _kitty_set_agent_status(status: str, notify_title: str = '', notify_body: str = '') -> None:
    b64 = base64.b64encode(status.encode('utf-8')).decode('ascii')
    # Terminate with ST (\x1b\\) instead of BEL (\x07) so concurrent PTY writes can never leak a bell
    chunks = [f'\x1b]1337;SetUserVar=agent_status={b64}\x1b\\'.encode('ascii')]

    if notify_title:
        sess = _sanitize_osc_text(
            os.environ.get('SHPOOL_SESSION_NAME') or os.environ.get('KITTY_WINDOW_ID') or 'agent',
            24,
        )
        nid = re.sub(r'[^a-zA-Z0-9._+-]', '-', f'agent-{sess}')
        t = _sanitize_osc_text(notify_title, 64)
        b = _sanitize_osc_text(notify_body, 96)
        if b:
            chunks.append(
                f'\x1b]99;i={nid}:o=unfocused:d=0:p=title;{t}\x1b\\'
                f'\x1b]99;i={nid}:o=unfocused:d=1:p=body;{b}\x1b\\'.encode('utf-8')
            )
        else:
            chunks.append(f'\x1b]99;i={nid}:o=unfocused:d=1:p=title;{t}\x1b\\'.encode('utf-8'))

    _write_kitty_seq(b''.join(chunks))


def _run_tmux(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ['tmux', *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        timeout=1.0,
        check=False,
    )


def _tmux_set_agent_status(pane: str, status: str) -> None:
    if status == 'done':
        res = _run_tmux('display-message', '-p', '-t', pane, '#{window_active}')
        if res.returncode == 0 and res.stdout.strip() == '1':
            status = 'idle'
    _run_tmux('set-option', '-p', '-t', pane, '@agent_status', status)
    _run_tmux('set-option', '-w', '-t', pane, '@agent_status', status)
    _run_tmux('refresh-client', '-S')


def _context_label() -> tuple[str, str]:
    host = os.environ.get('KITTY_SSH_HOST', '').strip()
    sess = os.environ.get('SHPOOL_SESSION_NAME', '').strip()
    cwd_name = os.path.basename(os.getcwd().rstrip('/')) or '~'
    if host and sess:
        return (f'{host}:{sess}', cwd_name)
    if host:
        return (host, cwd_name)
    return ('local', cwd_name)


def _dispatch_status(status: str, notify_kind: str = '') -> None:
    tmux_pane = os.environ.get('TMUX_PANE', '').strip()
    if tmux_pane:
        _tmux_set_agent_status(tmux_pane, status)
        return
    if not _is_kitty_context():
        return

    title = ''
    body = ''
    if notify_kind:
        ctx, cwd_name = _context_label()
        if notify_kind == 'done':
            title = f'Agent done ({ctx})'
            body = f'Task finished in {cwd_name}'
        elif notify_kind == 'needs_input':
            title = f'Agent needs input ({ctx})'
            body = f'Waiting for response in {cwd_name}'
        elif notify_kind == 'error':
            title = f'Agent error ({ctx})'
            body = f'Error during turn in {cwd_name}'
    _kitty_set_agent_status(status, notify_title=title, notify_body=body)


def handle_event(event: str, payload: dict[str, Any]) -> None:
    if _is_nested_agent(payload):
        return

    norm = event.lower().replace('-', '_')
    subagent = _is_subagent(payload)

    if norm in ('pre_invocation', 'preinvocation', 'running'):
        if not subagent:
            _dispatch_status('running')
        return

    if norm in ('pre_tool_use', 'pretooluse', 'needs_input'):
        tool_call = payload.get('toolCall') or {}
        tool_name = str(tool_call.get('name') or '')
        if norm == 'needs_input' or tool_name in INTERACTIVE_TOOLS or tool_name.startswith('ask_'):
            _dispatch_status('needs_input', notify_kind='needs_input')
        elif not subagent:
            _dispatch_status('running')
        return

    if norm in ('post_tool_use', 'posttooluse'):
        tool_call = payload.get('toolCall') or {}
        tool_name = str(tool_call.get('name') or '')
        if not subagent or tool_name in INTERACTIVE_TOOLS or tool_name.startswith('ask_'):
            _dispatch_status('running')
        return

    if norm in ('stop', 'done'):
        if subagent:
            return
        err = payload.get('error')
        term_reason = str(payload.get('terminationReason') or '')
        # Proto3/protojson omits false booleans, so an absent fullyIdle on a real hook
        # payload means background tasks or subagents are still active (not done yet).
        has_hook_payload = any(
            k in payload
            for k in ('hookEventName', 'terminationReason', 'conversationId', 'executionNum', 'fullyIdle')
        )
        fully_idle = bool(payload.get('fullyIdle', not has_hook_payload))

        if err or term_reason.lower() == 'error':
            _dispatch_status('error', notify_kind='error')
        elif 'cancel' in term_reason.lower() or 'interrupt' in term_reason.lower():
            _dispatch_status('idle')
        elif not fully_idle and _has_blocking_background_work(payload):
            _dispatch_status('running')
        else:
            _dispatch_status('done', notify_kind='done')
        return

    if norm == 'idle':
        if not subagent:
            _dispatch_status('idle')
        return

    if norm == 'clear':
        if not subagent:
            _dispatch_status('')


def main() -> int:
    event = sys.argv[1] if len(sys.argv) > 1 else ''
    payload: dict[str, Any] = {}
    with suppress(Exception):
        if not sys.stdin.isatty():
            raw = sys.stdin.read()
            if raw.strip():
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    payload = parsed

    with suppress(Exception):
        handle_event(event, payload)

    # P1-3: Status-only hook must NEVER auto-approve tool execution (emit {} for PreToolUse).
    sys.stdout.write('{}\n')
    sys.stdout.flush()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
