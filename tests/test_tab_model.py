"""Unit tests for kitty_mux.tab_model, primary-pane anchoring, cross-consumer parity, and reload order."""

from __future__ import annotations

import os
import sys
import tempfile
import time
import types
from typing import Any
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: E402,F401

from kitty_mux import actions_nav
from kitty_mux import config as mux_config
from kitty_mux import kmux_tree
from kitty_mux import registry
from kitty_mux import remote_context
from kitty_mux import state as shpool_state
from kitty_mux import tab_model
from kitty_mux import telemetry


class _FakeWin:
    def __init__(
        self,
        wid: int,
        *,
        user_vars: dict[str, str] | None = None,
        title: str = '',
        needs_attention: bool = False,
        destroyed: bool = False,
        cwd_of_child: str = '',
        os_window_id: int = 1,
        session_name: str = '',
    ) -> None:
        self.id = wid
        self.user_vars: dict[str, str] = dict(user_vars or {})
        self.title = title
        self.needs_attention = needs_attention
        self.destroyed = destroyed
        self.cwd_of_child = cwd_of_child
        self.os_window_id = os_window_id
        self.created_in_session_name = session_name
        self.is_focused = False
        self.child = types.SimpleNamespace(argv=['/bin/zsh'], cmdline=['/bin/zsh'], foreground_processes=[])


class _FakeTab:
    def __init__(
        self,
        tid: int,
        windows: list[_FakeWin],
        *,
        active_window: _FakeWin | None = None,
        name: str = '',
        title: str = '',
        layout_name: str = 'splits',
        session_name: str = '',
    ) -> None:
        self.id = tid
        self.windows = list(windows)
        self.active_window = active_window if active_window is not None else (windows[0] if windows else None)
        self.name = name
        self.title = title
        self._current_layout_name = layout_name
        self.current_layout = types.SimpleNamespace(name=layout_name)
        self.created_in_session_name = session_name
        self.active_session_name = session_name


class TestTabModelPathAndBadges(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix='kmux-tabmodel-')
        self._cfg_path = os.path.join(self._td.name, 'kitty_mux.toml')
        with open(self._cfg_path, 'w', encoding='utf-8') as f:
            f.write(
                '[statusbar]\n'
                'use_osc_title = false\n'
                'home_dirs = ["/srv/home/alice"]\n'
                'path_workspace_patterns = [\n'
                '  "^/srv/workspaces/[^/]+/([^/]+)(?:/.*)?$",\n'
                '  "[invalid-regex",\n'
                ']\n'
                '[statusbar.host_aliases]\n'
                '"box-1.example.net" = "workbox"\n'
            )
        self._env_patch = mock.patch.dict(os.environ, {'KITTY_MUX_CONFIG': self._cfg_path})
        self._env_patch.start()
        mux_config.reload_config()

    def tearDown(self) -> None:
        self._env_patch.stop()
        mux_config.reload_config()
        self._td.cleanup()

    def test_workspace_or_dir_patterns_display_host_and_meaningful_titles(self) -> None:
        # Invalid regex is skipped cleanly without raising
        pats = tab_model.compile_path_workspace_patterns()
        self.assertEqual(len(pats), 1)

        self.assertEqual(tab_model.workspace_or_dir('/srv/workspaces/alice/proj/src/pkg'), 'proj')
        self.assertEqual(tab_model.workspace_or_dir('/srv/home/alice'), '~')
        self.assertEqual(tab_model.workspace_or_dir('/home/alice'), '~')
        self.assertEqual(tab_model.workspace_or_dir('~/'), '~')
        self.assertEqual(tab_model.workspace_or_dir('/'), '/')
        self.assertEqual(tab_model.workspace_or_dir('/home/alice/repos/demo/'), 'demo')
        self.assertEqual(tab_model.workspace_or_dir(''), '')
        self.assertEqual(tab_model.workspace_or_dir(None), '')

        self.assertEqual(tab_model.display_host('box-1.example.net'), 'workbox')
        self.assertEqual(tab_model.display_host('otherbox'), 'otherbox')
        self.assertEqual(tab_model.display_host(''), '')

        self.assertFalse(tab_model.is_meaningful_app_title(''))
        self.assertFalse(tab_model.is_meaningful_app_title('zsh'))
        self.assertFalse(tab_model.is_meaningful_app_title('-bash /tmp'))
        self.assertFalse(tab_model.is_meaningful_app_title('alice@devbox: ~/code'))
        self.assertFalse(tab_model.is_meaningful_app_title('less /var/log/syslog'))
        self.assertFalse(tab_model.is_meaningful_app_title('demo', '/home/alice/repos/demo'))
        self.assertFalse(tab_model.is_meaningful_app_title('proj', '/srv/workspaces/alice/proj/src'))
        self.assertTrue(tab_model.is_meaningful_app_title('nvim', '/home/alice/repos/demo'))
        self.assertTrue(tab_model.is_meaningful_app_title('cal-tui·0m'))

    def test_workspace_osc_title_and_ignore_title_patterns(self) -> None:
        sb_osc = {
            'home_dirs': ['/srv/home/alice'],
            'path_workspace_patterns': [r'^/srv/workspaces/[^/]+/([^/]+)(?:/.*)?$'],
            'use_osc_title': True,
            'ignore_title_patterns': [r'^Agent(:|$)', r'^\[[^\]]+\]\s'],
        }
        # With use_osc_title=False: workspace pane ignores OSC title and keeps workspace name.
        lbl_default, _ = tab_model.resolve_tab_label(
            raw_tab_title='\U000f0219 Design Doc…',
            host='box-1.example.net',
            session='kmux_w1_p1',
            is_ws_pane=True,
            remote_cwd='/srv/home/alice',
            sb_cfg={**sb_osc, 'use_osc_title': False},
        )
        self.assertEqual(lbl_default, '~')

        # With use_osc_title=True: meaningful app OSC title wins on workspace panes.
        lbl_doc, _ = tab_model.resolve_tab_label(
            raw_tab_title='\U000f0219 Design Doc…',
            host='box-1.example.net',
            session='kmux_w1_p1',
            is_ws_pane=True,
            remote_cwd='/srv/home/alice',
            sb_cfg=sb_osc,
        )
        self.assertEqual(lbl_doc, '\U000f0219 Design Doc…')

        # Titles matching ignore_title_patterns fall back to workspace/dir name.
        for noisy in ('Agent', 'Agent: Auto-Repair 9999', '[host] cli -c ~/proj'):
            self.assertFalse(tab_model.is_meaningful_app_title(noisy, sb_cfg=sb_osc))
            lbl_ws, _ = tab_model.resolve_tab_label(
                raw_tab_title=noisy,
                host='box-1.example.net',
                session='kmux_w1_p1',
                is_ws_pane=True,
                remote_cwd='/srv/workspaces/alice/proj/src',
                sb_cfg=sb_osc,
            )
            self.assertEqual(lbl_ws, 'proj')

        # Explicit user rename still overrides OSC title.
        lbl_exp, _ = tab_model.resolve_tab_label(
            explicit_name='custom-tab',
            raw_tab_title='\U000f0219 Design Doc…',
            host='box-1.example.net',
            session='kmux_w1_p1',
            is_ws_pane=True,
            remote_cwd='/srv/home/alice',
            sb_cfg=sb_osc,
        )
        self.assertEqual(lbl_exp, 'custom-tab')

        # Secondary split pane OSC title must NEVER leak onto tab when primary pane has empty/ignored title.
        w_primary = _FakeWin(
            1,
            title='Agent: Task',
            user_vars={'shpool_host': 'box-1.example.net', 'shpool_session': 'kmux_w1_p1', 'shpool_ws_id': 'w1', 'remote_cwd': '/srv/workspaces/alice/lane/src'},
        )
        w_secondary = _FakeWin(
            2,
            title='\U000f0219 Side Doc…',
            user_vars={'shpool_host': 'box-1.example.net', 'shpool_session': 'kmux_w1_p2', 'shpool_ws_id': 'w1', 'remote_cwd': '/srv/home/alice'},
        )
        summary = tab_model.summarize_tab(
            [w_primary, w_secondary],
            active_window=w_secondary,
            raw_tab_title='\U000f0219 Side Doc…',
            context_fn=lambda w: {
                'host': w.user_vars.get('shpool_host'),
                'session': w.user_vars.get('shpool_session'),
                'ws_id': w.user_vars.get('shpool_ws_id'),
                'cwd': w.user_vars.get('remote_cwd'),
            },
            sb_cfg=sb_osc,
        )
        self.assertEqual(summary['label'], 'lane')

        # Even if primary pane has NO title at all, secondary split OSC title still does not leak.
        w_primary_empty = _FakeWin(
            3,
            title='',
            user_vars={'shpool_host': 'box-1.example.net', 'shpool_session': 'kmux_w1_p3', 'shpool_ws_id': 'w1', 'remote_cwd': '/srv/workspaces/alice/lane/src'},
        )
        summary_empty = tab_model.summarize_tab(
            [w_primary_empty, w_secondary],
            active_window=w_secondary,
            raw_tab_title='\U000f0219 Side Doc…',
            context_fn=lambda w: {
                'host': w.user_vars.get('shpool_host'),
                'session': w.user_vars.get('shpool_session'),
                'ws_id': w.user_vars.get('shpool_ws_id'),
                'cwd': w.user_vars.get('remote_cwd'),
            },
            sb_cfg=sb_osc,
        )
        self.assertEqual(summary_empty['label'], 'lane')

    def test_extract_title_badge_is_strictly_gated_on_pin_icon_and_vcs_counts(self) -> None:
        # Unpinned titles never extract badges
        self.assertEqual(tab_model.extract_title_badge('man (1)', pin_icon=''), '')
        self.assertEqual(tab_model.extract_title_badge('docs (now)', pin_icon=''), '')
        self.assertEqual(tab_model.extract_title_badge('notes·0m', pin_icon='   '), '')

        # Pinned titles extract count/alert badges across candidate sequence
        self.assertEqual(tab_model.extract_title_badge('cal·now', pin_icon='C'), 'now')
        self.assertEqual(tab_model.extract_title_badge('cal·0m', pin_icon='C'), '0m')
        self.assertEqual(tab_model.extract_title_badge('chat (4)', pin_icon='M'), '4')
        self.assertEqual(tab_model.extract_title_badge('cal·25m', pin_icon='C'), '25m')
        self.assertEqual(tab_model.extract_title_badge(('plain', 'cal·0m'), pin_icon='C'), '0m')

        # Explicit pin_badge wins over title fallback
        self.assertEqual(
            tab_model.extract_pane_pin_badge(
                {'pin_icon': 'C', 'pin_badge': '9'},
                window_title='cal·0m',
            ),
            '9',
        )
        # Unpinned pane with no explicit pin_badge returns ''
        self.assertEqual(
            tab_model.extract_pane_pin_badge({}, window_title='docs (now)', tab_name='docs (now)'),
            '',
        )

        # VCS unresolved & submit counts
        self.assertEqual(tab_model.parse_vcs_badge_counts(''), (0, 0))
        self.assertEqual(tab_model.parse_vcs_badge_counts('\uf0e53'), (3, 0))
        self.assertEqual(tab_model.parse_vcs_badge_counts('\uf0e52 \uf4274'), (2, 4))
        self.assertEqual(tab_model.parse_vcs_badge_counts('\uf0e51 \uf0e52 \uf4273'), (3, 3))


class TestSelectPrimaryWindow(unittest.TestCase):
    def test_anchors_to_first_non_aux_managed_pane_regardless_of_split_focus(self) -> None:
        w_main = _FakeWin(1, user_vars={'shpool_session': 'kmux_w1_p1', 'remote_cwd': '/srv/proj'})
        w_side = _FakeWin(2, user_vars={'shpool_session': 'kmux_w1_p2', 'remote_cwd': '/srv/docs'})
        w_aux = _FakeWin(3, user_vars={'kmux_aux_pane': '1', 'shpool_session': 'kmux_w1_p3', 'remote_cwd': '/srv/vcs'})

        # Focus moves from w_main -> w_side -> w_aux: primary stays anchored on w_main!
        for active in (w_main, w_side, w_aux, None):
            chosen = tab_model.select_primary_window([w_aux, w_main, w_side], active)
            self.assertIs(chosen, w_main)

        # Once w_main is destroyed, promotes w_side cleanly
        w_main.destroyed = True
        self.assertIs(tab_model.select_primary_window([w_aux, w_main, w_side], w_aux), w_side)

    def test_fallbacks_for_unmanaged_mixed_remote_hint_and_aux_only_tabs(self) -> None:
        w_local_a = _FakeWin(10, cwd_of_child='/home/alice/projA')
        w_local_b = _FakeWin(11, cwd_of_child='/tmp/side')
        w_rem_hint = _FakeWin(12, user_vars={'remote_cwd': '/srv/work'})
        w_managed = _FakeWin(13, user_vars={'shpool_session': 'kmux_w1_p9'})
        w_aux1 = _FakeWin(14, user_vars={'kmux_aux_pane': '1'})
        w_aux2 = _FakeWin(15, user_vars={'kmux_aux_pane': '1'})

        # Managed pane wins over unmanaged pane even when unmanaged pane is active
        self.assertIs(tab_model.select_primary_window([w_local_a, w_managed], w_local_a), w_managed)

        # Remote-hint pane wins over plain local pane
        self.assertIs(tab_model.select_primary_window([w_local_a, w_rem_hint], w_local_a), w_rem_hint)

        # Unmanaged multi-pane local tab anchors to first non-aux pane rather than flipping on split focus
        self.assertIs(tab_model.select_primary_window([w_local_a, w_local_b], w_local_b), w_local_a)
        self.assertIs(tab_model.select_primary_window([w_aux1, w_local_a, w_local_b], w_aux1), w_local_a)

        # Aux-only tab falls back to active_window if live, else first aux pane
        self.assertIs(tab_model.select_primary_window([w_aux1, w_aux2], w_aux2), w_aux2)
        self.assertIs(tab_model.select_primary_window([w_aux1, w_aux2], None), w_aux1)

        # Empty or all-destroyed windows
        self.assertIs(tab_model.select_primary_window([], w_local_a), w_local_a)
        self.assertIsNone(tab_model.select_primary_window([], None))
        w_dead = _FakeWin(16, destroyed=True)
        self.assertIsNone(tab_model.select_primary_window([w_dead], w_dead))


class TestClassifyPaneAlert(unittest.TestCase):
    def test_high_low_mute_none_and_attach_grace_rules(self) -> None:
        # High alerts
        for kw in (
            {'needs_attention': True},
            {'has_notification': True},
            {'agent_status': 'done'},
            {'agent_status': 'needs_input'},
            {'agent_status': 'error'},
            {'user_vars': {'pin_icon': 'C', 'pin_badge': 'now'}},
            {'user_vars': {'pin_icon': 'C', 'pin_badge': '0m'}},
            {'user_vars': {'pin_icon': 'C'}, 'window_title': 'cal·now'},
            {'user_vars': {'notify_priority': 'high'}},
        ):
            res = tab_model.classify_pane_alert(**kw)
            self.assertTrue(res['is_high'], kw)
            self.assertFalse(res['is_low'], kw)

        # Low alerts (running suppresses bell from High)
        for kw in (
            {'agent_status': 'running', 'needs_attention': True, 'has_notification': True},
            {'user_vars': {'pin_icon': 'M', 'pin_badge': '4'}},
            {'user_vars': {'pin_icon': 'M'}, 'window_title': 'chat (3)'},
            {'user_vars': {'tab_badge': '\uf0e52'}},
            {'user_vars': {'notify_priority': 'low'}},
        ):
            res = tab_model.classify_pane_alert(**kw)
            self.assertFalse(res['is_high'], kw)
            self.assertTrue(res['is_low'], kw)

        # Countdown 25m and unpinned (now) are neither High nor Low
        r_25m = tab_model.classify_pane_alert(user_vars={'pin_icon': 'C', 'pin_badge': '25m'})
        self.assertFalse(r_25m['is_high'])
        self.assertFalse(r_25m['is_low'])
        r_unpin = tab_model.classify_pane_alert(user_vars={}, window_title='docs (now)')
        self.assertFalse(r_unpin['is_high'])
        self.assertFalse(r_unpin['is_low'])
        self.assertEqual(r_unpin['pin_badge'], '')

        # notify_priority='none' and notify_suppress='1' suppress alerts while keeping display agent/badge
        r_none = tab_model.classify_pane_alert(
            user_vars={'notify_priority': 'none', 'pin_icon': 'C', 'pin_badge': '0m'},
            agent_status='done',
            needs_attention=True,
        )
        self.assertFalse(r_none['is_high'])
        self.assertFalse(r_none['is_low'])
        self.assertEqual(r_none['display_agent_status'], 'done')
        self.assertEqual(r_none['pin_badge'], '0m')

        # Attach grace downgrades done/error -> idle and suppresses bell/done, keeps running & pin 0m
        r_grace_done = tab_model.classify_pane_alert(
            agent_status='done',
            needs_attention=True,
            in_attach_grace=True,
        )
        self.assertEqual(r_grace_done['display_agent_status'], 'idle')
        self.assertFalse(r_grace_done['is_high'])
        self.assertFalse(r_grace_done['has_bell'])

        r_grace_pin = tab_model.classify_pane_alert(
            user_vars={'pin_icon': 'C', 'pin_badge': '0m'},
            agent_status='running',
            in_attach_grace=True,
        )
        self.assertTrue(r_grace_pin['is_high'])
        self.assertTrue(r_grace_pin['is_low'])


class TestCrossConsumerParity(unittest.TestCase):
    def setUp(self) -> None:
        registry.reset_for_tests()
        telemetry.clear_telemetry_cache()
        self._td = tempfile.TemporaryDirectory(prefix='kmux-parity-')
        self._cfg_path = os.path.join(self._td.name, 'kitty_mux.toml')
        with open(self._cfg_path, 'w', encoding='utf-8') as f:
            f.write(
                '[statusbar]\n'
                'use_osc_title = false\n'
                'home_dirs = ["/srv/home/alice"]\n'
                'path_workspace_patterns = [\n'
                '  "^/srv/workspaces/[^/]+/([^/]+)(?:/.*)?$",\n'
                ']\n'
                '[statusbar.host_aliases]\n'
                '"box-1.example.net" = "workbox"\n'
            )
        self._env_patch = mock.patch.dict(os.environ, {'KITTY_MUX_CONFIG': self._cfg_path})
        self._env_patch.start()
        mux_config.reload_config()

    def tearDown(self) -> None:
        self._env_patch.stop()
        mux_config.reload_config()
        self._td.cleanup()
        telemetry.clear_telemetry_cache()
        registry.reset_for_tests()

    def test_managed_split_focus_stays_anchored_across_tab_bar_cmd_f_and_cmd_s(self) -> None:
        """Focusing a secondary split in another directory must NOT flip tab label in tab_bar, Cmd+F, or Cmd+S."""
        ssh_p1 = ['/usr/bin/python3', remote_context._SSH_SCRIPT_REALPATH, '--session=kmux_w1_p1', '--ws-id=w1', 'box-1.example.net']
        ssh_p2 = ['/usr/bin/python3', remote_context._SSH_SCRIPT_REALPATH, '--session=kmux_w1_p2', '--ws-id=w1', 'box-1.example.net']
        ssh_p3 = ['/usr/bin/python3', remote_context._SSH_SCRIPT_REALPATH, '--session=kmux_w1_p3', '--ws-id=w1', 'box-1.example.net']

        # 1. Cmd+S (kmux_tree.resolve_ls_tab_summary)
        ls_tab = {
            'id': 10,
            'title': 'docs-viewer',
            'title_overridden': False,
            'layout': 'splits',
            'windows': [
                {
                    'id': 101,
                    'is_active': False,
                    'title': 'Agent',
                    'cmdline': ssh_p1,
                    'user_vars': {
                        'shpool_ws_id': 'w1',
                        'shpool_session': 'kmux_w1_p1',
                        'remote_cwd': '/srv/workspaces/alice/proj/src',
                    },
                },
                {
                    'id': 102,
                    'is_active': True,
                    'title': 'docs-viewer',
                    'cmdline': ssh_p2,
                    'user_vars': {
                        'shpool_ws_id': 'w1',
                        'shpool_session': 'kmux_w1_p2',
                        'remote_cwd': '/srv/workspaces/alice/docs/src',
                        'tab_name': 'side-hijack-ignored',
                    },
                },
                {
                    'id': 103,
                    'is_active': False,
                    'title': 'vcs',
                    'cmdline': ssh_p3,
                    'user_vars': {
                        'kmux_aux_pane': '1',
                        'shpool_ws_id': 'w1',
                        'shpool_session': 'kmux_w1_p3',
                        'tab_badge': '\uf0e52',
                    },
                },
            ],
        }
        ls_summary = kmux_tree.resolve_ls_tab_summary(ls_tab, {})
        self.assertEqual(ls_summary['label'], 'proj')
        self.assertEqual(ls_summary['tab_badge'], '\uf0e52')

        # 2. Cmd+F (actions_nav._build_tabs_snapshot)
        w1 = _FakeWin(101, title='Agent', user_vars=dict(ls_tab['windows'][0]['user_vars']))
        w2 = _FakeWin(102, title='docs-viewer', user_vars=dict(ls_tab['windows'][1]['user_vars']))
        w3 = _FakeWin(103, title='vcs', user_vars=dict(ls_tab['windows'][2]['user_vars']))
        tab_obj = _FakeTab(10, [w1, w2, w3], active_window=w2, title='docs-viewer')
        tm = types.SimpleNamespace(os_window_id=1, tabs=[tab_obj], active_tab=tab_obj, active_window=w2)
        boss = types.SimpleNamespace(all_tab_managers=[tm])
        ctx_map = {
            101: {'host': 'box-1.example.net', 'session': 'kmux_w1_p1', 'cwd': '/srv/workspaces/alice/proj/src'},
            102: {'host': 'box-1.example.net', 'session': 'kmux_w1_p2', 'cwd': '/srv/workspaces/alice/docs/src'},
            103: {'host': 'box-1.example.net', 'session': 'kmux_w1_p3', 'cwd': '/srv/workspaces/alice/vcs/src'},
        }
        with mock.patch.object(shpool_state, 'detect_remote_context', side_effect=lambda w: ctx_map[w.id]), \
             mock.patch.object(telemetry, 'effective_agent_status', return_value=''), \
             mock.patch.object(telemetry, 'is_window_in_shpool_attach_grace', return_value=False):
            snap = actions_nav._build_tabs_snapshot(boss, cur_ow=1)
        self.assertEqual(len(snap), 1)
        self.assertEqual(snap[0]['label'], 'proj')
        self.assertEqual(snap[0]['tab_badge'], '\uf0e52')

        # 3. Tab bar (tab_bar._tab_summary, when Kitty runtime is available)
        try:
            from kitty_mux import tab_bar
        except ImportError:
            return
        tbd = types.SimpleNamespace(
            tab_id=10,
            title='docs-viewer',
            layout_name='splits',
            num_windows=3,
            needs_attention=False,
        )
        with mock.patch.object(tab_bar, '_get_tab_obj', return_value=tab_obj), \
             mock.patch.object(telemetry, 'detect_remote_context', side_effect=lambda w: ctx_map[w.id]), \
             mock.patch.object(telemetry, 'effective_agent_status', return_value=''), \
             mock.patch.object(telemetry, 'is_window_in_shpool_attach_grace', return_value=False):
            tb_summary = tab_bar._tab_summary(tbd)
        self.assertEqual(tb_summary['label'], 'proj')
        self.assertEqual(tb_summary['tab_badge'], '\uf0e52')
        self.assertEqual(tb_summary['label'], snap[0]['label'])
        self.assertEqual(tb_summary['label'], ls_summary['label'])

    def test_unmanaged_local_split_focus_stays_anchored_and_multipane_alerts_match(self) -> None:
        """Unmanaged local tab stays anchored to primary pane; mixed notify_priority=none + sibling bell alerts."""
        # Unmanaged local tab: pane 0 in ~/myproj (zsh), pane 1 active in /tmp (docs)
        ls_local = {
            'id': 20,
            'title': 'docs',
            'title_overridden': False,
            'layout': 'splits',
            'windows': [
                {'id': 201, 'is_active': False, 'title': 'zsh', 'cwd': '/home/alice/myproj', 'user_vars': {}},
                {'id': 202, 'is_active': True, 'title': 'docs', 'cwd': '/tmp', 'user_vars': {}},
            ],
        }
        ls_loc_sum = kmux_tree.resolve_ls_tab_summary(ls_local, {})
        self.assertEqual(ls_loc_sum['label'], 'myproj')

        # Mixed notify_priority='none' pane + alerting normal sibling + multi-pane pin_badge ('5' vs '0m')
        ls_mixed = {
            'id': 21,
            'title': 'mixed',
            'title_overridden': True,
            'layout': 'splits',
            'windows': [
                {'id': 203, 'is_active': True, 'needs_attention': True, 'user_vars': {'notify_priority': 'none', 'pin_icon': 'C', 'pin_badge': '5'}},
                {'id': 204, 'is_active': False, 'needs_attention': True, 'user_vars': {'pin_icon': 'C', 'pin_badge': '0m'}},
            ],
        }
        ls_mix_sum = kmux_tree.resolve_ls_tab_summary(ls_mixed, {})
        self.assertEqual(ls_mix_sum['pin_badge'], '0m')
        self.assertTrue(ls_mix_sum['has_alert'])
        self.assertTrue(ls_mix_sum['has_bell'])
        self.assertEqual(ls_mix_sum['notify_priority'], '')

        # Same tab under actions_nav._build_tabs_snapshot
        w_n = _FakeWin(203, needs_attention=True, user_vars={'notify_priority': 'none', 'pin_icon': 'C', 'pin_badge': '5'})
        w_a = _FakeWin(204, needs_attention=True, user_vars={'pin_icon': 'C', 'pin_badge': '0m'})
        t_mix = _FakeTab(21, [w_n, w_a], name='mixed')
        tm = types.SimpleNamespace(os_window_id=1, tabs=[t_mix], active_tab=t_mix, active_window=w_n)
        boss = types.SimpleNamespace(all_tab_managers=[tm])
        with mock.patch.object(shpool_state, 'detect_remote_context', return_value={'host': None, 'session': None, 'cwd': '/tmp'}), \
             mock.patch.object(telemetry, 'effective_agent_status', return_value=''), \
             mock.patch.object(telemetry, 'is_window_in_shpool_attach_grace', return_value=False):
            snap = actions_nav._build_tabs_snapshot(boss, cur_ow=1)
        self.assertEqual(snap[0]['pin_badge'], '0m')
        self.assertTrue(snap[0]['has_alert'])
        self.assertEqual(snap[0]['notify_priority'], '')

    def test_tab_bar_uses_sticky_host_meta_when_volatile_telemetry_expires(self) -> None:
        try:
            from kitty_mux import tab_bar
        except ImportError:
            self.skipTest('requires Kitty runtime')

        # Seed expired volatile telemetry + sticky host metadata for 'devbox'
        with telemetry._LOCK:
            telemetry._TELEMETRY['devbox'] = {
                'ok': True,
                'os_id': 'ubuntu',
                'session_cwds': {'kmux_w1_p1': '/srv/workspaces/alice/app/src'},
                'updated_at': time.monotonic() - (telemetry.TELEMETRY_STALE_AFTER + 30.0),
            }
            telemetry._STICKY_HOST_META['devbox'] = {
                'os_id': 'ubuntu',
                'session_cwds': {'kmux_w1_p1': '/srv/workspaces/alice/app/src'},
                'updated_at': time.monotonic() - 120.0,
            }

        # Volatile telemetry has expired (>45s)
        self.assertIsNone(telemetry.get_host_telemetry('devbox'))
        # Yet tab_bar still resolves sticky session CWD and Ubuntu distro icon (no flicker!)
        self.assertEqual(tab_bar._resolve_remote_session_cwd('devbox', 'kmux_w1_p1'), '/srv/workspaces/alice/app/src')
        self.assertEqual(tab_bar._remote_host_icon(_FakeWin(1), 'devbox'), tab_bar.REMOTE_OS_ICONS['ubuntu'])


class TestAdminReloadOrderAndTelemetry(unittest.TestCase):
    def _import_actions_admin(self) -> Any:
        try:
            from kitty_mux import actions_admin
            return actions_admin
        except ImportError:
            self.skipTest('requires Kitty runtime')

    def test_reload_modules_contains_var_schema_and_tab_model_in_dependency_order(self) -> None:
        actions_admin = self._import_actions_admin()
        mods = actions_admin.RELOAD_MODULES
        self.assertIn('kitty_mux.var_schema', mods)
        self.assertIn('kitty_mux.tab_model', mods)
        self.assertLess(mods.index('kitty_mux.var_schema'), mods.index('kitty_mux.ssh_util'))
        self.assertLess(mods.index('kitty_mux.var_schema'), mods.index('kitty_mux.state'))
        self.assertLess(mods.index('kitty_mux.tab_model'), mods.index('kitty_mux.kmux_tree'))
        self.assertLess(mods.index('kitty_mux.tab_model'), mods.index('kitty_mux.tab_bar'))
        self.assertLess(mods.index('kitty_mux.tab_model'), mods.index('kitty_mux.actions_nav'))

    def test_reload_telemetry_module_preserves_sticky_host_meta_and_notifications(self) -> None:
        actions_admin = self._import_actions_admin()
        fake_mod = types.ModuleType('kitty_mux.telemetry')
        fake_mod._LOCK = telemetry._LOCK  # type: ignore[attr-defined]
        fake_mod._STOP_EVENT = mock.Mock()  # type: ignore[attr-defined]
        fake_mod._POLL_EVENT = mock.Mock()  # type: ignore[attr-defined]
        fake_mod._POLLER_THREAD = None  # type: ignore[attr-defined]

        exported = {
            'poll_hosts': {'devbox'},
            'notifications': {42: {'title': 'Done', 'kind': 'done'}},
            'tab_bar_overrides': {7: True},
            'telemetry': {},
            'sticky_host_meta': {
                'devbox': {'os_id': 'debian', 'session_cwds': {'kmux_w1_p1': '/srv/app'}, 'updated_at': 10.0}
            },
            'cpu_prev': {},
            'attach_grace_ts': {},
            'active_grace_wids': set(),
            'version': 5,
        }
        imported_states: list[Any] = []
        reg_hosts: list[set[str]] = []
        poll_reqs: list[bool] = []

        fake_mod.export_reload_state = lambda: exported  # type: ignore[attr-defined]

        def _fake_import(st: Any) -> set[str]:
            imported_states.append(st)
            return set(st['poll_hosts'])

        fake_mod.import_reload_state = _fake_import  # type: ignore[attr-defined]
        fake_mod.register_poll_hosts = lambda hs: reg_hosts.append(set(hs))  # type: ignore[attr-defined]
        fake_mod.request_telemetry_poll = lambda: poll_reqs.append(True)  # type: ignore[attr-defined]

        with mock.patch.dict(sys.modules, {'kitty_mux.telemetry': fake_mod}), \
             mock.patch.object(actions_admin.importlib, 'reload', return_value=fake_mod):
            actions_admin._reload_telemetry_module()

        self.assertEqual(len(imported_states), 1)
        self.assertEqual(imported_states[0]['sticky_host_meta']['devbox']['os_id'], 'debian')
        self.assertEqual(
            imported_states[0]['sticky_host_meta']['devbox']['session_cwds'],
            {'kmux_w1_p1': '/srv/app'},
        )
        self.assertEqual(imported_states[0]['notifications'][42]['title'], 'Done')
        self.assertEqual(reg_hosts, [{'devbox'}])
        self.assertEqual(poll_reqs, [True])


class TestTabRenameAndPinIconInteraction(unittest.TestCase):
    def test_explicit_tab_name_ignores_secondary_pane_pin_icon(self) -> None:
        w1 = _FakeWin(1, title='Agent', user_vars={'shpool_session': 'kmux_w1_p1'})
        w2 = _FakeWin(
            2,
            title='doc:Design',
            user_vars={'shpool_session': 'kmux_w1_p2', 'pin_icon': '󰈙', 'tab_badge': '󰈙1'},
        )
        # Explicitly renamed multi-pane tab: primary pane is NOT pinned -> must NOT inherit secondary pin_icon
        s_named = tab_model.summarize_tab([w1, w2], explicit_name='work', raw_tab_title='work')
        self.assertEqual(s_named['label'], 'work')
        self.assertEqual(s_named['pin_icon'], '')
        self.assertEqual(s_named['tab_badge'], '󰈙1')

        # Unnamed 2-pane pinned tab (e.g. dashboard split alongside agent): still inherits sibling pin_icon
        s_unnamed = tab_model.summarize_tab([w1, w2], explicit_name='', raw_tab_title='Agent')
        self.assertEqual(s_unnamed['pin_icon'], '󰈙')

        # Single-pane tab where primary pane itself is pinned (e.g. goto launch with --tab-title): keeps pin_icon
        s_primary = tab_model.summarize_tab([w2], explicit_name='Docs', raw_tab_title='Docs')
        self.assertEqual(s_primary['pin_icon'], '󰈙')

    def test_handle_rename_tab_clears_pin_icon_on_non_empty_name_and_persists(self) -> None:
        try:
            from kitty_mux import actions_nav
        except ImportError:
            self.skipTest('requires Kitty runtime')

        w1 = _FakeWin(10, title='Shell', user_vars={'shpool_session': 'kmux_w1_p1'})
        w2 = _FakeWin(11, title='Docs', user_vars={'shpool_session': 'kmux_w1_p2', 'pin_icon': '󰈙', 'tab_badge': '󰈙1'})

        class _FakeRenameTab:
            def __init__(self, tid: int, wins: list[Any]) -> None:
                self.id = tid
                self.windows = list(wins)
                self.active_window = wins[0]
                self.name = ''
                self.title = 'Shell'
                self.renaming_in_window = 0

            def set_title(self, t: str) -> None:
                self.name = t
                if t:
                    self.title = t

        tab = _FakeRenameTab(55, [w1, w2])
        w1.tabref = lambda: tab  # type: ignore[attr-defined]
        w2.tabref = lambda: tab  # type: ignore[attr-defined]

        tm = mock.Mock()
        tm.os_window_id = 1
        captured_cb: list[Any] = []

        class _FakeBoss:
            def __init__(self) -> None:
                self.window_id_map = {10: w1, 11: w2}

            def tab_for_id(self, tid: int) -> Any:
                return tab if tid == 55 else None

            def get_line(self, prompt: str, cb: Any, **kwargs: Any) -> Any:
                captured_cb.append((prompt, cb, kwargs))
                return types.SimpleNamespace(id=999)

        boss = _FakeBoss()
        persisted: list[tuple[list[Any], dict[str, str]]] = []
        saved: list[Any] = []

        with mock.patch.object(actions_nav, '_persist_pane_vars_for_windows', side_effect=lambda ws, vs: persisted.append((list(ws), dict(vs)))), \
             mock.patch.object(actions_nav, '_resolve_tab_manager_for_tab', return_value=tm), \
             mock.patch.object(actions_nav.shpool_state, 'os_window_id_for_window', return_value=1), \
             mock.patch.object(actions_nav.shpool_state, 'get_workspace_for_window', return_value={'ws_id': 'w1'}), \
             mock.patch.object(actions_nav.shpool_state, 'window_session_name', return_value='devbox:w1'), \
             mock.patch.object(actions_nav.ws_sync, 'schedule_save', side_effect=lambda *a, **kw: saved.append((a, kw))):
            actions_nav.handle_rename_tab(['kitten.py', 'rename_tab'], 10, boss, w1, tab)
            self.assertEqual(len(captured_cb), 1)
            self.assertEqual(tab.renaming_in_window, 999)
            # Simulate user entering 'work'
            captured_cb[0][1]('work')

        self.assertEqual(tab.name, 'work')
        self.assertEqual(tab.renaming_in_window, 0)
        self.assertNotIn('pin_icon', w2.user_vars)
        self.assertEqual(w2.user_vars.get('tab_badge'), '󰈙1')
        self.assertEqual(persisted, [([w2], {'pin_icon': ''})])
        self.assertEqual(len(saved), 1)
        tm.mark_tab_bar_dirty.assert_called_once()

        # Empty title resets tab.name without stripping pin_icon
        w2.user_vars['pin_icon'] = '󰈙'
        persisted.clear()
        with mock.patch.object(actions_nav, '_persist_pane_vars_for_windows', side_effect=lambda ws, vs: persisted.append((list(ws), dict(vs)))), \
             mock.patch.object(actions_nav, '_resolve_tab_manager_for_tab', return_value=tm), \
             mock.patch.object(actions_nav.shpool_state, 'os_window_id_for_window', return_value=1), \
             mock.patch.object(actions_nav.shpool_state, 'get_workspace_for_window', return_value={'ws_id': 'w1'}), \
             mock.patch.object(actions_nav.shpool_state, 'window_session_name', return_value='devbox:w1'), \
             mock.patch.object(actions_nav.ws_sync, 'schedule_save'):
            actions_nav.handle_rename_tab(['kitten.py', 'rename_tab', ''], 10, boss, w1, tab)
        self.assertEqual(tab.name, '')
        self.assertEqual(w2.user_vars.get('pin_icon'), '󰈙')
        self.assertEqual(persisted, [])

    def test_program_status_extraction_and_urgency_mapping(self) -> None:
        # Maps OSC 7501 states and prioritizes blocked > error > done > working > idle
        recs = [
            {'id': 'a', 'state': 'working', 'app': 'agent', 'msg': 'Step 1'},
            {'id': 'b', 'state': 'done', 'app': 'agent', 'msg': 'Finished'},
            {'id': 'c', 'state': 'blocked', 'kind': 'permission', 'app': 'agent', 'msg': 'Approve?'},
        ]
        top = tab_model.extract_program_status_record({'program_status': recs})
        self.assertIsNotNone(top)
        self.assertEqual(top['state'], 'blocked')
        self.assertEqual(top['kind'], 'permission')
        self.assertEqual(top['msg'], 'Approve?')
        self.assertEqual(tab_model.program_status_to_agent_status({'program_status': recs}), 'needs_input')

        # Equal urgency prefers latest record (matching Kitty OrderedDict recency)
        tied = [
            {'id': '1', 'state': 'working', 'msg': 'older'},
            {'id': '2', 'state': 'working', 'msg': 'newer'},
        ]
        self.assertEqual(tab_model.extract_program_status_record(tied)['msg'], 'newer')

        # Legacy user_vars['agent_status'] is ignored when program_status is absent
        w_legacy = {'id': 1, 'user_vars': {'agent_status': 'done'}}
        s = tab_model.summarize_tab([w_legacy], active_window=w_legacy)
        self.assertEqual(s['agent_status'], '')
        self.assertFalse(s['has_alert_agent'])


if __name__ == '__main__':
    unittest.main()
