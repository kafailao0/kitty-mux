"""Unit tests for hooks/kitty_agent_hook.py (P0-6 and P2-5)."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

import _bootstrap

REPO_DIR = _bootstrap.ensure_local_kitty_mux()
HOOK_PATH = os.path.join(REPO_DIR, 'hooks', 'kitty_agent_hook.py')


def _load_hook_module():
    spec = importlib.util.spec_from_file_location('kitty_agent_hook_unit', HOOK_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestKittyAgentHook(unittest.TestCase):
    def setUp(self) -> None:
        env_patcher = mock.patch.dict(os.environ, {}, clear=True)
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        self.hook = _load_hook_module()

    # --- Nested agent & subagent filtering ---

    def test_nested_agent_ignored(self) -> None:
        cases = [
            ({'ANTIGRAVITY_AGENT': '1'}, {}),
            ({'ANTIGRAVITY_SOURCE_METADATA': 'sdk'}, {}),
            ({}, {'artifactDirectoryPath': '/tmp/user/.gemini/antigravity-sdk/art'}),
            ({}, {'transcriptPath': '/tmp/user/.gemini/antigravity-sdk/t.jsonl'}),
        ]
        for env, payload in cases:
            with mock.patch.dict(os.environ, env, clear=True), \
                 mock.patch.object(self.hook, '_dispatch_status') as m_disp:
                self.hook.handle_event('pre_invocation', payload)
                self.hook.handle_event('pre_tool_use', {**payload, 'toolCall': {'name': 'ask_question'}})
                self.hook.handle_event('stop', payload)
                m_disp.assert_not_called()

    def test_subagent_detection_variants(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertTrue(self.hook._is_subagent({'isSubagent': True}))
            self.assertTrue(self.hook._is_subagent({'parentConversationId': 'root-1', 'conversationId': 'sub-1'}))
            self.assertTrue(self.hook._is_subagent({'parentConversationId': 'root-1'}))
            self.assertTrue(self.hook._is_subagent({'rootConversationId': 'root-1', 'conversationId': 'sub-1'}))
            self.assertFalse(self.hook._is_subagent({'rootConversationId': 'root-1', 'conversationId': 'root-1'}))
            self.assertFalse(self.hook._is_subagent({'parentConversationId': 'c1', 'conversationId': 'c1'}))
            self.assertFalse(self.hook._is_subagent({}))

        with mock.patch.dict(os.environ, {'ANTIGRAVITY_PARENT_CONVERSATION_ID': 'root-1'}, clear=True):
            self.assertTrue(self.hook._is_subagent({'conversationId': 'sub-1'}))
        with mock.patch.dict(os.environ, {'ANTIGRAVITY_ROOT_CONVERSATION_ID': 'root-1'}, clear=True):
            self.assertTrue(self.hook._is_subagent({'conversationId': 'sub-1'}))
            self.assertFalse(self.hook._is_subagent({'conversationId': 'root-1'}))

    def test_subagent_non_interactive_events_ignored(self) -> None:
        sub_payloads = [
            {'isSubagent': True, 'conversationId': 'sub-1'},
            {'parentConversationId': 'root-1', 'conversationId': 'sub-1'},
            {'rootConversationId': 'root-1', 'conversationId': 'sub-1'},
        ]
        with mock.patch.object(self.hook, '_dispatch_status') as m_disp:
            for payload in sub_payloads:
                self.hook.handle_event('pre_invocation', payload)
                self.hook.handle_event('pre_tool_use', {**payload, 'toolCall': {'name': 'read_file'}})
                self.hook.handle_event('post_tool_use', {**payload, 'toolCall': {'name': 'read_file'}})
                self.hook.handle_event('stop', payload)
                self.hook.handle_event('idle', payload)
                self.hook.handle_event('clear', payload)
            m_disp.assert_not_called()

    def test_subagent_interactive_pre_and_post_tool_use_transitions(self) -> None:
        """Subagent ask_* tools alert on PreToolUse and clear needs_input -> running on PostToolUse."""
        cases = (
            ('ask_question', 'question'),
            ('ask_permission', 'permission'),
            ('ask_custom_permission', 'permission'),
            ('ask_custom_flow', 'question'),
        )
        for tool, expected_kind in cases:
            payload = {
                'parentConversationId': 'root-1',
                'conversationId': 'sub-1',
                'toolCall': {'name': tool},
            }
            with mock.patch.object(self.hook, '_dispatch_status') as m_disp:
                self.hook.handle_event('pre_tool_use', payload)
                m_disp.assert_called_once_with(
                    'needs_input', notify_kind='needs_input', blocked_kind=expected_kind
                )

            with mock.patch.object(self.hook, '_dispatch_status') as m_disp:
                self.hook.handle_event('post_tool_use', payload)
                m_disp.assert_called_once_with('running')

    # --- Proto3 omitted fullyIdle & statusline.load_transcript_activity ---

    def test_stop_proto3_omitted_fully_idle_consults_statusline_active_bg(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tpath = os.path.join(td, 'transcript.jsonl')
            with open(tpath, 'w', encoding='utf-8') as f:
                f.write('{}\n')

            fake_sl = types.ModuleType('statusline')
            fake_sl.load_transcript_activity = mock.MagicMock(
                return_value={'has_active_bg': True, 'has_active_subagents': False}
            )
            payload = {
                'hookEventName': 'Stop',
                'conversationId': 'conv-1',
                'terminationReason': 'NO_TOOL_CALL',
                'transcriptPath': tpath,
                # fullyIdle intentionally omitted (proto3 omits false bools)
            }
            with mock.patch.dict(sys.modules, {'statusline': fake_sl}), \
                 mock.patch.object(self.hook, '_dispatch_status') as m_disp:
                self.hook.handle_event('stop', payload)

            fake_sl.load_transcript_activity.assert_called_once_with(tpath, conv_id='conv-1')
            m_disp.assert_called_once_with('running')

    def test_stop_proto3_omitted_fully_idle_consults_statusline_active_subagents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tpath = os.path.join(td, 'transcript.jsonl')
            with open(tpath, 'w', encoding='utf-8') as f:
                f.write('{}\n')

            fake_sl = types.ModuleType('statusline')
            fake_sl.load_transcript_activity = mock.MagicMock(
                return_value={'has_active_bg': False, 'has_active_subagents': True}
            )
            payload = {
                'conversationId': 'conv-2',
                'terminationReason': 'NO_TOOL_CALL',
                'transcriptPath': tpath,
            }
            with mock.patch.dict(sys.modules, {'statusline': fake_sl}), \
                 mock.patch.object(self.hook, '_dispatch_status') as m_disp:
                self.hook.handle_event('stop', payload)

            m_disp.assert_called_once_with('running')

    def test_stop_proto3_omitted_fully_idle_daemon_only_sets_done(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tpath = os.path.join(td, 'transcript.jsonl')
            with open(tpath, 'w', encoding='utf-8') as f:
                f.write('{}\n')

            fake_sl = types.ModuleType('statusline')
            fake_sl.load_transcript_activity = mock.MagicMock(
                return_value={'has_active_bg': False, 'has_active_subagents': False}
            )
            payload = {
                'hookEventName': 'Stop',
                'conversationId': 'conv-3',
                'terminationReason': 'NO_TOOL_CALL',
                'transcriptPath': tpath,
            }
            with mock.patch.dict(sys.modules, {'statusline': fake_sl}), \
                 mock.patch.object(self.hook, '_dispatch_status') as m_disp:
                self.hook.handle_event('stop', payload)

            m_disp.assert_called_once_with('done', notify_kind='done')

    def test_stop_explicit_fully_idle_false_with_and_without_statusline(self) -> None:
        # Without transcriptPath -> conservative default keeps running
        with mock.patch.object(self.hook, '_dispatch_status') as m_disp:
            self.hook.handle_event('stop', {'terminationReason': 'NO_TOOL_CALL', 'fullyIdle': False})
            m_disp.assert_called_once_with('running')

        # With statusline saying no blocking bg work (daemon/cron only) -> done
        with tempfile.TemporaryDirectory() as td:
            tpath = os.path.join(td, 'transcript.jsonl')
            with open(tpath, 'w', encoding='utf-8') as f:
                f.write('{}\n')
            fake_sl = types.ModuleType('statusline')
            fake_sl.load_transcript_activity = mock.MagicMock(
                return_value={'has_active_bg': False, 'has_active_subagents': False}
            )
            with mock.patch.dict(sys.modules, {'statusline': fake_sl}), \
                 mock.patch.object(self.hook, '_dispatch_status') as m_disp:
                self.hook.handle_event(
                    'stop',
                    {
                        'conversationId': 'conv-4',
                        'terminationReason': 'NO_TOOL_CALL',
                        'fullyIdle': False,
                        'transcriptPath': tpath,
                    },
                )
                m_disp.assert_called_once_with('done', notify_kind='done')

    def test_stop_generic_fallback_when_statusline_absent(self) -> None:
        # Omitted fullyIdle + statusline absent + explicit activeSubagents -> running
        with mock.patch.object(self.hook, '_load_statusline_activity', return_value=None), \
             mock.patch.object(self.hook, '_dispatch_status') as m_disp:
            self.hook.handle_event(
                'stop',
                {'hookEventName': 'Stop', 'terminationReason': 'NO_TOOL_CALL', 'activeSubagents': 1},
            )
            m_disp.assert_called_once_with('running')

        # Omitted fullyIdle + statusline absent + no active keys -> done (never hangs)
        with mock.patch.object(self.hook, '_load_statusline_activity', return_value=None), \
             mock.patch.object(self.hook, '_dispatch_status') as m_disp:
            self.hook.handle_event(
                'stop',
                {'hookEventName': 'Stop', 'terminationReason': 'NO_TOOL_CALL'},
            )
            m_disp.assert_called_once_with('done', notify_kind='done')

        # Explicit fullyIdle=True skips transcript lookup
        with mock.patch.object(self.hook, '_load_statusline_activity') as m_load, \
             mock.patch.object(self.hook, '_dispatch_status') as m_disp:
            self.hook.handle_event(
                'stop',
                {'terminationReason': 'NO_TOOL_CALL', 'fullyIdle': True, 'transcriptPath': '/tmp/x'},
            )
            m_load.assert_not_called()
            m_disp.assert_called_once_with('done', notify_kind='done')

        # Empty manual Stop payload -> done
        with mock.patch.object(self.hook, '_dispatch_status') as m_disp:
            self.hook.handle_event('stop', {})
            m_disp.assert_called_once_with('done', notify_kind='done')

    def test_stop_error_and_cancel_variants(self) -> None:
        for payload in (
            {'error': 'boom', 'terminationReason': 'NO_TOOL_CALL'},
            {'terminationReason': 'ERROR'},
            {'terminationReason': 'error'},
        ):
            with mock.patch.object(self.hook, '_dispatch_status') as m_disp:
                self.hook.handle_event('stop', payload)
                m_disp.assert_called_once_with('error', notify_kind='error')

        for reason in ('USER_CANCELED', 'user_cancelled', 'INTERRUPTED'):
            with mock.patch.object(self.hook, '_dispatch_status') as m_disp:
                self.hook.handle_event('stop', {'terminationReason': reason})
                m_disp.assert_called_once_with('idle')

    # --- OSC 7501 wire format & ST terminator ---

    def test_osc7501_uses_st_terminator_and_base64_text(self) -> None:
        with mock.patch.dict(os.environ, {'KITTY_WINDOW_ID': '9'}, clear=True), \
             mock.patch.object(self.hook, '_write_kitty_seq', return_value=True) as m_write:
            self.hook._kitty_set_agent_status('running')

        m_write.assert_called_once()
        raw = m_write.call_args[0][0]
        self.assertEqual(raw, b'\x1b]7501;state=working:app=agy\x1b\\')
        self.assertNotIn(b'\x07', raw)

        # Blocked with kind + base64 title/msg
        with mock.patch.dict(os.environ, {'KITTY_WINDOW_ID': '9'}, clear=True), \
             mock.patch.object(self.hook, '_write_kitty_seq', return_value=True) as m_write:
            self.hook._kitty_set_agent_status(
                'needs_input', notify_title='Agent needs input', notify_body='Waiting in repo', kind='permission'
            )
        raw_b = m_write.call_args[0][0]
        t_b64 = base64.b64encode(b'Agent needs input').decode('ascii')
        m_b64 = base64.b64encode(b'Waiting in repo').decode('ascii')
        self.assertEqual(
            raw_b,
            f'\x1b]7501;state=blocked:kind=permission:app=agy:title={t_b64}:msg={m_b64}\x1b\\'.encode('ascii'),
        )
        self.assertNotIn(b'\x07', raw_b)

        # Clear emits state=clear
        with mock.patch.dict(os.environ, {'KITTY_WINDOW_ID': '9'}, clear=True), \
             mock.patch.object(self.hook, '_write_kitty_seq', return_value=True) as m_write:
            self.hook._kitty_set_agent_status('')
        self.assertEqual(m_write.call_args[0][0], b'\x1b]7501;state=clear\x1b\\')

    def test_osc7501_payload_parses_cleanly_in_kitty_when_available(self) -> None:
        try:
            import kitty.program_status as ps
        except ImportError:
            self.skipTest('requires Kitty runtime')
        for status, kind, title, msg, exp_state in (
            ('running', '', '', '', 'working'),
            ('needs_input', 'question', 'Needs input', 'Answer prompt', 'blocked'),
            ('needs_input', 'permission', 'Permission', 'Approve bash', 'blocked'),
            ('done', '', 'Agent done', 'Task finished in repo', 'done'),
            ('error', '', 'Agent error', 'Failed turn', 'error'),
            ('idle', '', '', '', 'idle'),
        ):
            seq = self.hook._build_osc7501_seq(status, kind=kind, title=title, msg=msg)
            self.assertTrue(seq.startswith(b'\x1b]7501;'))
            self.assertTrue(seq.endswith(b'\x1b\\'))
            body = seq[len(b'\x1b]7501;'):-2]
            st = ps.ProgramStatus()
            _reply, changed = st.handle_escape_code(body)
            self.assertTrue(changed)
            recs = st.as_list()
            self.assertEqual(len(recs), 1)
            self.assertEqual(recs[0]['state'], exp_state)
            self.assertEqual(recs[0]['title'], title)
            self.assertEqual(recs[0]['msg'], msg)
        clear_seq = self.hook._build_osc7501_seq('')
        st = ps.ProgramStatus()
        st.handle_escape_code(b'state=working:app=agy')
        st.handle_escape_code(clear_seq[len(b'\x1b]7501;'):-2])
        self.assertEqual(st.as_list(), [])

    def test_context_label_uses_session_precedence(self) -> None:
        with mock.patch('os.getcwd', return_value='/work/repo'):
            with mock.patch.dict(
                os.environ, {'KITTY_SSH_HOST': 'devbox', 'ZMX_SESSION': 'kmux_w1_p1'}, clear=True
            ):
                self.assertEqual(self.hook._context_label(), ('devbox:kmux_w1_p1', 'repo'))

            with mock.patch.dict(
                os.environ, {'KITTY_SSH_HOST': 'devbox', 'KMUX_SESSION': 'kmux_w2_p1'}, clear=True
            ):
                self.assertEqual(self.hook._context_label(), ('devbox:kmux_w2_p1', 'repo'))

            with mock.patch.dict(
                os.environ, {'ZMX_SESSION': 'kmux_loc_p1', 'KITTY_WINDOW_ID': '3'}, clear=True
            ):
                self.assertEqual(self.hook._context_label(), ('local:kmux_loc_p1', 'repo'))

            with mock.patch.dict(os.environ, {'ZMX_SESSION': 'kmux_rem_p1'}, clear=True):
                self.assertEqual(self.hook._context_label(), ('kmux_rem_p1', 'repo'))

            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertEqual(self.hook._context_label(), ('local', 'repo'))

    def test_remote_and_local_kitty_write_osc7501_to_pty(self) -> None:
        for env in (
            {'ZMX_SESSION': 'kmux_loc_p1', 'KITTY_WINDOW_ID': '11'},
            {'ZMX_SESSION': 'kmux_rem_p1', 'KITTY_SSH_HOST': 'devbox'},
        ):
            with mock.patch.dict(os.environ, env, clear=True), \
                 mock.patch.object(self.hook, '_write_kitty_seq', return_value=True) as m_write:
                self.hook._kitty_set_agent_status('done', notify_title='Agent done', notify_body='Finished')
            m_write.assert_called_once()
            sent = m_write.call_args[0][0].decode('ascii')
            self.assertTrue(sent.startswith('\x1b]7501;state=done:'))
            self.assertNotIn('1337', sent)
            self.assertNotIn('\x1b]99;', sent)

    def test_is_kitty_context_includes_zmx_and_kmux_session(self) -> None:
        for env in (
            {'ZMX_SESSION': 'kmux_1'},
            {'KMUX_SESSION': 'kmux_2'},
            {'SHPOOL_SESSION_NAME': 'sp1'},
            {'KITTY_WINDOW_ID': '1'},
            {'KITTY_TTY': '/dev/ttys001'},
            {'TERM': 'xterm-kitty'},
        ):
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertTrue(self.hook._is_kitty_context(), env)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(self.hook._is_kitty_context())

    def test_tmux_fallback_checks_session_attached_before_downgrading_done(self) -> None:
        # Attached + active -> idle
        with mock.patch.object(
            self.hook,
            '_run_tmux',
            side_effect=[
                subprocess.CompletedProcess(['tmux'], 0, stdout='1:1\n'),
                subprocess.CompletedProcess(['tmux'], 0, stdout=''),
                subprocess.CompletedProcess(['tmux'], 0, stdout=''),
                subprocess.CompletedProcess(['tmux'], 0, stdout=''),
            ],
        ) as m_tmux:
            self.hook._tmux_set_agent_status('%5', 'done')
        self.assertEqual(m_tmux.call_args_list[1].args, ('set-option', '-p', '-t', '%5', '@agent_status', 'idle'))

        # Detached session with window_active=1 -> stays done!
        with mock.patch.object(
            self.hook,
            '_run_tmux',
            side_effect=[
                subprocess.CompletedProcess(['tmux'], 0, stdout='0:1\n'),
                subprocess.CompletedProcess(['tmux'], 0, stdout=''),
                subprocess.CompletedProcess(['tmux'], 0, stdout=''),
                subprocess.CompletedProcess(['tmux'], 0, stdout=''),
            ],
        ) as m_tmux:
            self.hook._tmux_set_agent_status('%5', 'done')
        self.assertEqual(m_tmux.call_args_list[1].args, ('set-option', '-p', '-t', '%5', '@agent_status', 'done'))

    def test_write_kitty_seq_fallback_order(self) -> None:
        # 1. /dev/tty succeeds directly -> KITTY_TTY and ancestor walk skipped
        with mock.patch.dict(os.environ, {'KITTY_TTY': '/dev/ttys009'}, clear=True), \
             mock.patch.object(self.hook, '_open_tty_fd', return_value=7) as m_open, \
             mock.patch('os.write') as m_write, \
             mock.patch('os.close') as m_close, \
             mock.patch.object(self.hook, '_find_ancestor_tty') as m_anc:
            self.assertTrue(self.hook._write_kitty_seq(b'seq'))
        m_open.assert_called_once_with('/dev/tty')
        m_write.assert_called_once_with(7, b'seq')
        m_close.assert_called_once_with(7)
        m_anc.assert_not_called()

        # 2. /dev/tty unavailable -> tries KITTY_TTY
        with mock.patch.dict(os.environ, {'KITTY_TTY': '/dev/ttys009'}, clear=True), \
             mock.patch.object(self.hook, '_open_tty_fd', side_effect=[None, 8]) as m_open, \
             mock.patch('os.write') as m_write, \
             mock.patch('os.close') as m_close, \
             mock.patch.object(self.hook, '_find_ancestor_tty') as m_anc:
            self.assertTrue(self.hook._write_kitty_seq(b'seq'))
        self.assertEqual([c.args[0] for c in m_open.call_args_list], ['/dev/tty', '/dev/ttys009'])
        m_write.assert_called_once_with(8, b'seq')
        m_close.assert_called_once_with(8)
        m_anc.assert_not_called()

        # 3. Both /dev/tty and KITTY_TTY unavailable -> falls back to _find_ancestor_tty
        with mock.patch.dict(os.environ, {'KITTY_TTY': '/dev/ttys009'}, clear=True), \
             mock.patch.object(self.hook, '_open_tty_fd', side_effect=[None, None, 12]) as m_open, \
             mock.patch('os.write') as m_write, \
             mock.patch('os.close') as m_close, \
             mock.patch.object(self.hook, '_find_ancestor_tty', return_value='/dev/ttys012'):
            self.assertTrue(self.hook._write_kitty_seq(b'seq'))
        self.assertEqual([c.args[0] for c in m_open.call_args_list], ['/dev/tty', '/dev/ttys009', '/dev/ttys012'])
        m_write.assert_called_once_with(12, b'seq')
        m_close.assert_called_once_with(12)

    # --- PreToolUse stdout JSON contract (P2-5) ---

    def test_main_stdout_contract_pre_tool_use_vs_other_events(self) -> None:
        # PreToolUse variants MUST emit {"decision": "allow"} (even on error or nested agent)
        for argv_ev, stdin_str in (
            ('pre_tool_use', '{"toolCall":{"name":"ask_question"}}'),
            ('PreToolUse', '{"toolCall":{"name":"run_command"}}'),
            ('pre-tool-use', 'not-valid-json'),
            ('custom', '{"hookEventName":"PreToolUse"}'),
        ):
            buf_out = io.StringIO()
            with mock.patch.object(self.hook.sys, 'argv', ['kitty_agent_hook.py', argv_ev]), \
                 mock.patch.object(self.hook.sys, 'stdin', io.StringIO(stdin_str)), \
                 mock.patch.object(self.hook.sys, 'stdout', buf_out), \
                 mock.patch.object(self.hook, 'handle_event', side_effect=RuntimeError('boom')):
                rc = self.hook.main()
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf_out.getvalue().strip()), {'decision': 'allow'})

        # Other events MUST emit {}
        for argv_ev in ('pre_invocation', 'post_tool_use', 'stop', 'idle', 'clear'):
            buf_out = io.StringIO()
            with mock.patch.object(self.hook.sys, 'argv', ['kitty_agent_hook.py', argv_ev]), \
                 mock.patch.object(self.hook.sys, 'stdin', io.StringIO('{}')), \
                 mock.patch.object(self.hook.sys, 'stdout', buf_out), \
                 mock.patch.object(self.hook, '_dispatch_status'):
                rc = self.hook.main()
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf_out.getvalue().strip()), {})


if __name__ == '__main__':
    unittest.main()
