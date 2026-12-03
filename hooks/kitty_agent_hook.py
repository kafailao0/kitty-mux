#!/usr/bin/env python3
"""Unified Antigravity CLI (`agy`) lifecycle hook for Kitty (+ zmx/shpool) and tmux.

Maps agent lifecycle events (PreInvocation, PreToolUse, PostToolUse, Stop) to:
- Kitty / kitty-mux: OSC 1337 SetUserVar=agent_status (running|idle|needs_input|done|error)
  terminated with ST (\\x1b\\\\), or `kmux-ctl set-var` in remote/detached kmux sessions,
  plus OSC 99 desktop notifications with o=unfocused (only notifies when unfocused) and a
  per-pane unique notification identifier (`i=agent-<session>`).
- tmux (when $TMUX_PANE is set): pane & window @agent_status options + status refresh.

Expected `hooks.json` matcher contract:
- `PreToolUse` and `PostToolUse` should be registered with `"matcher": "ask_.*"` so the
  hook only runs on interactive prompt tools (`ask_question`, `ask_permission`,
  `ask_custom_permission`).
- For `PreToolUse`, stdout emits `{"decision":"allow"}` as required by the hook schema
  (emitting `{}` leaves `decision` empty and causes the hook engine to deny the tool call;
  `"allow"` is a neutral pass-through to the normal permission engine, not auto-approve).
- All other events emit `{}`.

Features:
- Ignores nested SDK/agent runs (ANTIGRAVITY_AGENT, ANTIGRAVITY_SOURCE_METADATA, antigravity-sdk).
- Filters subagent PreInvocation / Stop / non-interactive tool events while alerting on
  subagent `ask_*` tools in PreToolUse AND clearing `needs_input -> running` in PostToolUse.
- Distinguishes error, cancel/interrupt, and active blocking background work (handling
  proto3 omitted `fullyIdle` and integrating with sibling `statusline.load_transcript_activity`
  when installed alongside the hook, with safe fallback when absent).
- Resolves the owning PTY reliably even from detached hook runners via /dev/tty, KITTY_TTY,
  or PPID walk.
"""

from __future__ import annotations

import base64
from contextlib import suppress
import json
import os
import re
import shutil
import subprocess
import sys
from typing import Any

INTERACTIVE_TOOLS = frozenset({
    'ask_question',
    'ask_permission',
    'ask_custom_permission',
})


def _is_interactive_tool(tool_name: str) -> bool:
    return tool_name in INTERACTIVE_TOOLS or tool_name.startswith('ask_')


def _tool_name(payload: dict[str, Any]) -> str:
    tool_call = payload.get('toolCall')
    if isinstance(tool_call, dict):
        return str(tool_call.get('name') or '')
    return ''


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


def _load_statusline_activity(transcript_path: str, conv_id: str) -> dict[str, Any] | None:
    """Query sibling `statusline.load_transcript_activity` when available."""
    if not transcript_path or not os.path.exists(transcript_path):
        return None
    script_dir = os.path.dirname(os.path.abspath(__file__))
    if script_dir and script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    with suppress(Exception):
        import statusline  # type: ignore[import-not-found]
        loader = getattr(statusline, 'load_transcript_activity', None)
        if callable(loader):
            st = loader(transcript_path, conv_id=conv_id)
            if isinstance(st, dict):
                return st
    return None


def _has_blocking_background_work(payload: dict[str, Any]) -> bool:
    """Return True if non-daemon background tasks or subagents appear active."""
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

    transcript_path = str(payload.get('transcriptPath') or '')
    if transcript_path:
        st = _load_statusline_activity(
            transcript_path,
            conv_id=str(payload.get('conversationId') or ''),
        )
        if isinstance(st, dict):
            return bool(st.get('has_active_bg') or st.get('has_active_subagents'))

    # Conservative default only when payload explicitly reports fullyIdle=False
    # and transcript inspection is unavailable.
    if payload.get('fullyIdle') is False:
        return True
    return False


# --- Kitty / kitty-mux / zmx / shpool helpers ---

def _current_kmux_session() -> str:
    return (
        os.environ.get('ZMX_SESSION')
        or os.environ.get('KMUX_SESSION')
        or ''
    ).strip()


def _pane_session_id() -> str:
    """Return the most specific pane/session identifier available."""
    for key in ('ZMX_SESSION', 'KMUX_SESSION', 'SHPOOL_SESSION_NAME', 'KITTY_WINDOW_ID'):
        val = os.environ.get(key, '').strip()
        if val:
            return val
    return ''


def _find_kmux_ctl() -> str:
    for name in ('kmux', 'kmux-ctl'):
        found = shutil.which(name)
        if found and os.path.basename(os.path.realpath(found)) != 'kmux.py':
            return found
        cand = os.path.expanduser(f'~/.local/bin/{name}')
        if os.path.isfile(cand) and os.access(cand, os.X_OK) and os.path.basename(os.path.realpath(cand)) != 'kmux.py':
            return cand
    return ''


def _kmux_ctl_set_var(session: str, key: str, value: str) -> bool:
    if not session:
        return False
    kmux_ctl = _find_kmux_ctl()
    if not kmux_ctl:
        return False
    with suppress(Exception):
        res = subprocess.run(
            [kmux_ctl, 'set-var', '--target', session, key, value],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=1.5,
            check=False,
        )
        return res.returncode == 0
    return False


def _is_kitty_context() -> bool:
    return bool(
        os.environ.get('ZMX_SESSION')
        or os.environ.get('KMUX_SESSION')
        or os.environ.get('SHPOOL_SESSION_NAME')
        or os.environ.get('KITTY_WINDOW_ID')
        or os.environ.get('KITTY_TTY')
        or os.environ.get('KITTY_PID')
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
        for _ in range(12):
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
        for _ in range(12):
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
    candidates: list[str] = ['/dev/tty']
    env_tty = os.environ.get('KITTY_TTY', '').strip()
    if env_tty and env_tty != 'not a tty' and env_tty != '/dev/tty':
        candidates.append(env_tty)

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
    # Terminate with ST (\x1b\\) instead of BEL (\x07) so concurrent PTY writes can never leak a bell.
    osc1337 = f'\x1b]1337;SetUserVar=agent_status={b64}\x1b\\'.encode('ascii')

    osc99 = b''
    if notify_title:
        sess_raw = _pane_session_id()
        if not sess_raw:
            try:
                sess_raw = os.path.basename(os.getcwd().rstrip('/')) or 'agent'
            except OSError:
                sess_raw = 'agent'
        sess = _sanitize_osc_text(sess_raw, 48) or 'agent'
        nid = re.sub(r'[^a-zA-Z0-9._+-]', '-', f'agent-{sess}')
        t = _sanitize_osc_text(notify_title, 64)
        b = _sanitize_osc_text(notify_body, 96)
        # o=unfocused ensures Kitty only pops a desktop notification when this pane isn't focused.
        if b:
            osc99 = (
                f'\x1b]99;i={nid}:o=unfocused:d=0:p=title;{t}\x1b\\'
                f'\x1b]99;i={nid}:o=unfocused:d=1:p=body;{b}\x1b\\'
            ).encode('utf-8')
        else:
            osc99 = f'\x1b]99;i={nid}:o=unfocused:d=1:p=title;{t}\x1b\\'.encode('utf-8')

    kmux_sess = _current_kmux_session()
    prefer_kmux_ctl = bool(
        kmux_sess
        and (
            os.environ.get('KITTY_SSH_HOST')
            or os.environ.get('SSH_CONNECTION')
            or os.environ.get('KMUX_CTL_SOCK')
            or not os.environ.get('KITTY_WINDOW_ID')
        )
    )

    if prefer_kmux_ctl:
        set_ok = _kmux_ctl_set_var(kmux_sess, 'agent_status', status)
        payload_bytes = osc99 if set_ok else (osc1337 + osc99)
        if payload_bytes:
            _write_kitty_seq(payload_bytes)
        return

    # Local Kitty (including local zmx panes): fast direct PTY OSC 1337 (+ OSC 99),
    # falling back to kmux-ctl set-var if the hook runner is detached from any PTY.
    wrote = _write_kitty_seq(osc1337 + osc99)
    if not wrote and kmux_sess:
        _kmux_ctl_set_var(kmux_sess, 'agent_status', status)


# --- tmux fallback helpers ---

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
        res = _run_tmux('display-message', '-p', '-t', pane, '#{session_attached}:#{window_active}')
        parts = res.stdout.strip().split(':') if res.returncode == 0 else []
        if len(parts) == 2 and parts[0].isdigit() and int(parts[0]) > 0 and parts[1] == '1':
            status = 'idle'
    _run_tmux('set-option', '-p', '-t', pane, '@agent_status', status)
    _run_tmux('set-option', '-w', '-t', pane, '@agent_status', status)
    _run_tmux('refresh-client', '-S')


# --- Event dispatching ---

def _context_label() -> tuple[str, str]:
    host = os.environ.get('KITTY_SSH_HOST', '').strip()
    sess = _pane_session_id()
    try:
        cwd_name = os.path.basename(os.getcwd().rstrip('/')) or '~'
    except OSError:
        cwd_name = '~'
    if host and sess:
        return (f'{host}:{sess}', cwd_name)
    if host:
        return (host, cwd_name)
    if sess:
        return (f'local:{sess}', cwd_name) if os.environ.get('KITTY_WINDOW_ID') else (sess, cwd_name)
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
        tool_name = _tool_name(payload)
        if norm == 'needs_input' or _is_interactive_tool(tool_name):
            _dispatch_status('needs_input', notify_kind='needs_input')
        elif not subagent:
            _dispatch_status('running')
        return

    if norm in ('post_tool_use', 'posttooluse'):
        tool_name = _tool_name(payload)
        if not subagent or _is_interactive_tool(tool_name):
            _dispatch_status('running')
        return

    if norm in ('stop', 'done'):
        if subagent:
            return
        err = payload.get('error')
        term_reason = str(payload.get('terminationReason') or '')
        term_lower = term_reason.lower()
        # Proto3/protojson omits false booleans, so an absent fullyIdle on a real hook
        # payload means background tasks or subagents may still be active (not done yet).
        has_hook_payload = any(
            k in payload
            for k in (
                'hookEventName',
                'terminationReason',
                'conversationId',
                'executionNum',
                'fullyIdle',
                'transcriptPath',
            )
        )
        fully_idle = bool(payload.get('fullyIdle', not has_hook_payload))

        if err or term_lower == 'error':
            _dispatch_status('error', notify_kind='error')
        elif 'cancel' in term_lower or 'interrupt' in term_lower:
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

    norm = event.lower().replace('-', '_')
    hook_event_name = str(payload.get('hookEventName') or '').lower()
    # PreToolUse requires an explicit `decision` ("allow" is a neutral pass-through to the
    # permission engine, NOT auto-approve; emitting `{}` causes the engine to deny the tool).
    if norm in ('pre_tool_use', 'pretooluse', 'needs_input') or hook_event_name == 'pretooluse':
        sys.stdout.write('{"decision":"allow"}\n')
    else:
        sys.stdout.write('{}\n')
    sys.stdout.flush()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
