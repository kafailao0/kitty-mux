"""Tests for whole-tab overlay (`kmux overlay --in-tab`) lifecycle and integrations."""

from __future__ import annotations

import contextlib
import io
import os
import sys
import types
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: F401

from kitty_mux import (
    actions_transfer,
    ctl_server,
    kmux_ctl,
    mux as shpool_mux,
    registry,
    state as shpool_state,
)


class _FakeWindowList(list):
    """Minimal Kitty WindowList stub supporting grouped overlay stacks."""

    def __init__(self, groups: list[list[object]] | None = None) -> None:
        self._groups: list[list[object]] = [list(g) for g in (groups or [])]
        super().__init__([w for g in self._groups for w in g])

    def _sync_flat(self) -> None:
        self[:] = [w for g in self._groups for w in g]

    @property
    def groups(self) -> list[types.SimpleNamespace]:
        return [
            types.SimpleNamespace(id=getattr(g[0], 'id', idx + 1), windows=list(g))
            for idx, g in enumerate(self._groups)
            if g
        ]

    def windows_in_group_of(self, win: object) -> list[object]:
        wid = getattr(win, 'id', None)
        for g in self._groups:
            for item in g:
                if item is win or (wid is not None and getattr(item, 'id', None) == wid):
                    return list(g)
        return [win] if win in self else []

    def add_window(self, win: object, *, overlay_for: int | None = None) -> None:
        if overlay_for is not None:
            for g in self._groups:
                if any(getattr(w, 'id', None) == overlay_for for w in g):
                    g.append(win)
                    self._sync_flat()
                    return
        self._groups.append([win])
        self._sync_flat()

    def remove_window(self, win: object) -> object | None:
        wid = getattr(win, 'id', None)
        for g in list(self._groups):
            for idx, item in enumerate(g):
                if item is win or (wid is not None and getattr(item, 'id', None) == wid):
                    g.pop(idx)
                    if not g:
                        self._groups.remove(g)
                        self._sync_flat()
                        return self[-1] if self else None
                    self._sync_flat()
                    return g[-1]
        return None


class _FakeWin:
    def __init__(
        self,
        wid: int,
        *,
        os_window_id: int = 1,
        session_name: str = 'devbox:w1',
        user_vars: dict[str, str] | None = None,
        title: str = '',
    ) -> None:
        self.id = wid
        self.os_window_id = os_window_id
        self.created_in_session_name = session_name
        self.destroyed = False
        self.user_vars: dict[str, str] = dict(user_vars or {})
        self.title = title
        self.actions_on_removal: list[object] = []
        self.child = types.SimpleNamespace(pid=1000 + wid, argv=[], cmdline=[])
        self.child_exit_code = 0
        self.child_died = False
        self.is_focused = False
        self.tabref = lambda: None


class _FakeSplitsLayout:
    name = 'splits'

    def __init__(self, pairs: dict[str, object]) -> None:
        self._pairs = pairs

    def layout_state(self) -> dict[str, object]:
        return {
            'pairs': self._pairs,
            'opts': {
                'split_axis': 'vertical',
                'equalize_on_window_close': 'n',
                'proportional': 'n',
            },
        }


class _FakeTab:
    def __init__(
        self,
        tid: int,
        windows: list[_FakeWin],
        *,
        session_name: str = 'devbox:w1',
        layout_name: str = 'splits:split_axis=vertical',
        enabled_layouts: list[str] | None = None,
        splits_pairs: dict[str, object] | None = None,
    ) -> None:
        self.id = tid
        self.name = ''
        self.title = ''
        self.created_in_session_name = session_name
        self.windows = _FakeWindowList([[w] for w in windows])
        self.active_window: _FakeWin | None = windows[0] if windows else None
        self.enabled_layouts: list[str] = list(
            enabled_layouts if enabled_layouts is not None else ['splits:split_axis=vertical', 'stack']
        )
        self._current_layout_name = layout_name
        self._last_used_layout = ''
        self._splits_layout = _FakeSplitsLayout(
            splits_pairs or {'horizontal': False, 'one': windows[0].id if windows else 1, 'two': windows[1].id if len(windows) > 1 else None, 'bias': 0.20}
        )
        self._stack_layout = types.SimpleNamespace(name='stack')
        self._used_layouts: dict[str, object] = {
            'splits:split_axis=vertical': self._splits_layout,
        }
        self.current_layout: object = (
            self._stack_layout if layout_name.startswith('stack') else self._splits_layout
        )
        self.layout_history: list[str] = []
        for w in windows:
            w.tabref = lambda _t=self: _t

    def goto_layout(self, name: str) -> None:
        cand = name.strip().lower()
        matched = ''
        for el in self.enabled_layouts:
            if el == cand or el.split(':', 1)[0] == cand:
                matched = el
                break
        if not matched:
            return
        self._last_used_layout = self._current_layout_name
        self._current_layout_name = matched
        self.current_layout = (
            self._stack_layout if matched.split(':', 1)[0] == 'stack' else self._splits_layout
        )
        self._used_layouts[matched] = self.current_layout
        self.layout_history.append(matched)

    def set_active_window(self, win: object) -> None:
        if isinstance(win, int):
            win = next((w for w in self.windows if getattr(w, 'id', None) == win), None)
        if win is not None:
            self.active_window = win  # type: ignore[assignment]

    def attach_window(self, win: _FakeWin, overlay_for: int | None = None) -> None:
        self.windows.add_window(win, overlay_for=overlay_for)
        win.tabref = lambda _t=self: _t
        self.active_window = win

    def attach_window_at_edge(self, win: _FakeWin, _next_to: object, _horiz: bool, _after: bool) -> None:
        self.windows.add_window(win)
        win.tabref = lambda _t=self: _t
        self.active_window = win

    def remove_window(self, win: _FakeWin, destroy: bool = True, do_post_removal_update: bool = True) -> None:
        fallback = self.windows.remove_window(win)
        if self.active_window is win:
            self.active_window = fallback  # type: ignore[assignment]


class _FakeTM:
    def __init__(self, os_window_id: int, tabs: list[_FakeTab], active_tab: _FakeTab | None = None) -> None:
        self.os_window_id = os_window_id
        self.tabs = list(tabs)
        self.active_tab = active_tab or (tabs[0] if tabs else None)
        self.dirty_count = 0

    def set_active_tab(self, tab: _FakeTab) -> None:
        self.active_tab = tab

    def mark_tab_bar_dirty(self) -> None:
        self.dirty_count += 1

    def new_tab(self, empty_tab: bool = True, location: str = '') -> _FakeTab:
        nt = _FakeTab(500 + len(self.tabs), [], session_name='')
        self.tabs.append(nt)
        self.active_tab = nt
        return nt


class _FakeBoss:
    def __init__(self, tms: list[_FakeTM], active_window: _FakeWin | None = None) -> None:
        self.all_tab_managers = list(tms)
        self.os_window_map = {tm.os_window_id: tm for tm in tms}
        self.window_id_map: dict[int, _FakeWin] = {}
        for tm in tms:
            for t in tm.tabs:
                for w in t.windows:
                    self.window_id_map[w.id] = w
        self.active_window = active_window
        self.active_tab_manager = tms[0] if tms else None

    def set_active_window(self, w: _FakeWin) -> None:
        self.active_window = w

    def tab_for_id(self, tab_id: int) -> _FakeTab | None:
        for tm in self.all_tab_managers:
            for t in tm.tabs:
                if t.id == tab_id:
                    return t
        return None

    def _cleanup_tab_after_window_removal(self, tab: _FakeTab) -> None:
        for tm in list(self.all_tab_managers):
            if tab in tm.tabs and not list(tab.windows):
                tm.tabs.remove(tab)


def _simulate_kitty_close_window(boss: _FakeBoss, tab: _FakeTab, win: _FakeWin) -> None:
    """Mirror Kitty's Boss.on_child_death exact ordering: on_close -> remove_window -> actions_on_removal."""
    boss.window_id_map.pop(win.id, None)
    win.destroyed = True
    ctl_server.notify_window_closed(win)
    ctl_server.on_window_closed(boss, win)
    tab.remove_window(win, destroy=True, do_post_removal_update=True)
    for cb in list(win.actions_on_removal):
        cb(win)
    win.actions_on_removal.clear()
    registry.unregister_pane(win.id)


def _fake_fdt_focus(focused: list[int]) -> dict[str, object]:
    fake_fdt = types.ModuleType('kitty.fast_data_types')
    fake_fdt.focus_os_window = lambda wid: focused.append(int(wid))
    fake_fdt.get_os_window_size = lambda _wid: {
        'width': 1600, 'height': 900, 'cell_width': 10, 'cell_height': 20, 'xscale': 1.0, 'yscale': 1.0,
    }
    extra: dict[str, object] = {'kitty.fast_data_types': fake_fdt}
    if 'kitty' not in sys.modules:
        fk = types.ModuleType('kitty')
        fk.__path__ = []
        extra['kitty'] = fk
    return extra


class TestOverlayInTabCLI(unittest.TestCase):
    def test_cli_parses_in_tab_and_all_standard_options(self) -> None:
        captured: list[dict[str, object]] = []

        def fake_rpc(req: dict[str, object], timeout: float = 18.0) -> dict[str, object]:
            captured.append(dict(req))
            return {'ok': True, 'window_id': 42, 'session': 'kmux_w1_p3'}

        with mock.patch.object(kmux_ctl, '_rpc_call', side_effect=fake_rpc), \
             contextlib.redirect_stdout(io.StringIO()):
            rc1 = kmux_ctl.main([
                'overlay', '--in-tab', '--cwd', '/tmp/proj', '--title', 'Edit',
                '--env', 'FOO=bar', '--json', '-H', 'devbox', '--', 'nvim', 'main.py',
            ])
            rc2 = kmux_ctl.main([
                'overlay', '--in-tab', '--ephemeral', '--wait', '--json', '--', 'nvim', 'a.py',
            ])

        self.assertEqual([rc1, rc2], [0, 0])
        self.assertEqual(captured[0]['op'], 'overlay')
        self.assertTrue(captured[0]['in_tab'])
        self.assertFalse(captured[0]['in_pane'])
        self.assertFalse(captured[0]['ephemeral'])
        self.assertFalse(captured[0]['wait'])
        self.assertEqual(captured[0]['cwd'], '/tmp/proj')
        self.assertEqual(captured[0]['title'], 'Edit')
        self.assertEqual(captured[0]['env'], {'FOO': 'bar'})
        self.assertEqual(captured[0]['target_host'], 'devbox')
        self.assertEqual(captured[0]['cmd'], ['nvim', 'main.py'])

        self.assertTrue(captured[1]['in_tab'])
        self.assertTrue(captured[1]['ephemeral'])
        self.assertTrue(captured[1]['wait'])

    def test_cli_in_tab_and_in_pane_mutually_exclusive(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as ctx:
                kmux_ctl.main(['overlay', '--in-pane', '--in-tab', '--', 'nvim'])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn('not allowed with argument', stderr.getvalue())

    def test_server_rejects_in_pane_and_in_tab_together(self) -> None:
        v, err = ctl_server._validate_launch_request('overlay', {'in_pane': True, 'in_tab': True})
        self.assertIsNone(v)
        self.assertIn('mutually exclusive', err)

    def test_rpc_call_marks_caller_wid_from_overlay_when_env_set(self) -> None:
        sent: list[dict[str, object]] = []

        class _FakeSock:
            def __init__(self, *_a: object, **_kw: object) -> None:
                self._buf = b'{"ok":true}\n'

            def settimeout(self, _t: float) -> None:
                pass

            def connect(self, _p: str) -> None:
                pass

            def sendall(self, data: bytes) -> None:
                import json
                sent.append(json.loads(data.decode('utf-8')))

            def recv(self, _n: int) -> bytes:
                out, self._buf = self._buf, b''
                return out

            def close(self) -> None:
                pass

        with mock.patch.dict(os.environ, {
            'KMUX_PANE_TOKEN': 'tok-popup',
            'KMUX_CALLER_WID': '11',
        }, clear=False), \
             mock.patch.object(kmux_ctl.os.path, 'exists', return_value=True), \
             mock.patch.object(kmux_ctl.socket, 'socket', return_value=_FakeSock()):
            res = kmux_ctl._rpc_call({'op': 'overlay', 'in_tab': True}, sock_path='/tmp/fake.sock')
        self.assertTrue(res['ok'])
        self.assertEqual(sent[0]['caller_token'], 'tok-popup')
        self.assertEqual(sent[0]['caller_wid'], 11)
        self.assertTrue(sent[0]['caller_wid_from_overlay'])


class TestOverlayInTabLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        registry.reset_for_tests(disable_snapshots=True)
        ctl_server.reset_for_tests()

    def tearDown(self) -> None:
        ctl_server.reset_for_tests()
        registry.reset_for_tests(disable_snapshots=True)

    def _build_split_workspace(self) -> tuple[_FakeBoss, _FakeTM, _FakeTab, _FakeTab, _FakeWin, _FakeWin, _FakeWin]:
        sn = shpool_state.make_kitty_session_name('devbox', 'w1')
        registry.register_os_window_workspace(
            1, host='devbox', ws_id='w1', ws_name='dev',
            client_id='cid-1', owner_host='mac', session_name=sn, rev=1,
        )
        # Tab 1: top drawer (w10) + bottom main shell (w11)
        w10 = _FakeWin(10, session_name=sn, user_vars={'shpool_host': 'devbox', 'shpool_session': 'kmux_w1_p1', 'shpool_ws_id': 'w1', 'kmux_aux_pane': '1'}, title='drawer')
        w11 = _FakeWin(11, session_name=sn, user_vars={'shpool_host': 'devbox', 'shpool_session': 'kmux_w1_p2', 'shpool_ws_id': 'w1'}, title='shell')
        w12 = _FakeWin(12, session_name=sn, user_vars={'shpool_host': 'devbox', 'shpool_session': 'kmux_w1_p3', 'shpool_ws_id': 'w1'}, title='other-tab')
        registry.register_pane(10, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='dev', aux=True)
        registry.register_pane(11, host='devbox', session='kmux_w1_p2', ws_id='w1', ws_name='dev')
        registry.register_pane(12, host='devbox', session='kmux_w1_p3', ws_id='w1', ws_name='dev')

        tab1 = _FakeTab(100, [w10, w11], session_name=sn, splits_pairs={'horizontal': False, 'one': 10, 'two': 11, 'bias': 0.18})
        tab1.active_window = w10
        tab2 = _FakeTab(101, [w12], session_name=sn)
        tm = _FakeTM(1, [tab1, tab2], active_tab=tab1)
        boss = _FakeBoss([tm], active_window=w10)
        return (boss, tm, tab1, tab2, w10, w11, w12)

    def _make_launcher(
        self,
        boss: _FakeBoss,
        next_wid_start: int = 20,
        captured: list[tuple[list[str], str]] | None = None,
    ):
        counter = [next_wid_start]

        def _fake_launch(_boss, launch_args, *, target_tab=None, orig_win=None, **_kw):
            wid = counter[0]
            counter[0] += 1
            if captured is not None:
                captured.append((list(launch_args), ctl_server._tab_current_layout_name(target_tab)))
            uv: dict[str, str] = {}
            for tok in launch_args:
                if isinstance(tok, str) and tok.startswith('--var=') and '=' in tok[6:]:
                    k, v = tok[6:].split('=', 1)
                    uv[k] = v
            nw = _FakeWin(wid, os_window_id=getattr(orig_win, 'os_window_id', 1), user_vars=uv)
            boss.window_id_map[wid] = nw
            if target_tab is not None:
                overlay_for = getattr(orig_win, 'id', None) if '--type=overlay' in launch_args else None
                target_tab.attach_window(nw, overlay_for=overlay_for)
            return nw

        return _fake_launch

    def test_in_tab_from_split_drawer_covers_tab_and_restores_layout_and_focus_after_tab_switch(self) -> None:
        boss, tm, tab1, tab2, w10, w11, _w12 = self._build_split_workspace()
        captured: list[tuple[list[str], str]] = []
        focused_os: list[int] = []

        with mock.patch.dict(sys.modules, _fake_fdt_focus(focused_os)), \
             mock.patch.object(ctl_server, '_can_use_os_panel', return_value=True), \
             mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=self._make_launcher(boss, 20, captured)), \
             mock.patch.object(ctl_server.shpool_state, 'sync_tab_bar_filter'):
            res = ctl_server._op_launch(
                boss,
                'devbox',
                'overlay',
                {
                    'caller_session': 'kmux_w1_p1',
                    'in_tab': True,
                    'cwd': '/tmp/proj',
                    'title': 'main.py',
                    'ephemeral': False,
                    'cmd': ['nvim', 'main.py'],
                },
            )

        self.assertTrue(res['ok'])
        self.assertEqual(res['window_id'], 20)
        # ephemeral=False allocates a managed zmx session just like --in-pane
        self.assertTrue(res['session'].startswith('kmux_w1_p'))
        launch_args, layout_at_launch = captured[0]
        # Switched to stack BEFORE launch so nvim gets full-tab PTY geometry immediately
        self.assertEqual(layout_at_launch, 'stack')
        self.assertIn('--type=overlay', launch_args)
        self.assertNotIn('--type=os-panel', launch_args)
        self.assertIn('--var=kmux_in_tab_overlay=1', launch_args)
        self.assertIn('--next-to=id:10', launch_args)
        self.assertEqual(tab1._current_layout_name, 'stack')
        self.assertEqual(tab1.active_window.id, 20)
        self.assertEqual(focused_os, [1])

        w20 = boss.window_id_map[20]
        # Overlay is recognized as an in-pane/tab overlay (so Cmd+M pop, Cmd+W confirm, tab_bar pill work)
        self.assertTrue(registry.is_in_tab_overlay_window(w20))
        self.assertTrue(registry.is_overlay_window(w20, tab1))

        # Workspace serialization while --in-tab is open preserves underlying splits layout and active pane!
        ws_meta = registry.get_os_window_workspace(1, session_name='devbox:w1')
        assert ws_meta is not None
        snap = shpool_mux.serialize_tab_manager_to_workspace(tm, ws_meta)
        assert snap is not None
        self.assertEqual(snap['tabs'][0]['layout_name'], 'splits:split_axis=vertical')
        self.assertEqual(snap['tabs'][0]['active_pane_id'], 1)
        self.assertEqual(len(snap['tabs'][0]['panes']), 2)

        # User switches away to Tab 2 and switches back to Tab 1 while overlay is open
        tm.set_active_tab(tab2)
        self.assertIs(tm.active_tab, tab2)
        tm.set_active_tab(tab1)
        self.assertEqual(tab1._current_layout_name, 'stack')
        self.assertIs(tab1.active_window, w20)

        # Overlay exits (e.g. :q in nvim) -> exact previous splits layout & focus restored cleanly!
        _simulate_kitty_close_window(boss, tab1, w20)
        self.assertEqual(tab1._current_layout_name, 'splits:split_axis=vertical')
        self.assertIs(tab1.active_window, w10)
        self.assertIsNone(ctl_server.get_in_tab_overlay_tab_state(tab1.id))

    def test_in_tab_exiting_while_in_background_tab_restores_originating_tab_without_stealing_tab_focus(self) -> None:
        boss, tm, tab1, tab2, w10, w11, _w12 = self._build_split_workspace()
        tab1.active_window = w11  # bottom shell was active before overlay

        with mock.patch.dict(sys.modules, _fake_fdt_focus([])), \
             mock.patch.object(ctl_server, '_can_use_os_panel', return_value=True), \
             mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=self._make_launcher(boss, 20)), \
             mock.patch.object(ctl_server.shpool_state, 'sync_tab_bar_filter'):
            res = ctl_server._op_launch(
                boss, 'devbox', 'overlay',
                {'caller_session': 'kmux_w1_p1', 'in_tab': True, 'cmd': ['nvim', 'f.py']},
            )
        self.assertTrue(res['ok'])
        w20 = boss.window_id_map[20]
        self.assertEqual(tab1._current_layout_name, 'stack')
        self.assertIs(tab1.active_window, w20)

        # User switches to Tab 2 while overlay is running in Tab 1
        tm.set_active_tab(tab2)

        # Overlay exits in background Tab 1
        _simulate_kitty_close_window(boss, tab1, w20)

        # User stays on Tab 2 undisturbed, while Tab 1's splits & exact previous focus (w11!) are restored
        self.assertIs(tm.active_tab, tab2)
        self.assertEqual(tab1._current_layout_name, 'splits:split_axis=vertical')
        self.assertIs(tab1.active_window, w11)

    def test_in_tab_invoked_from_floating_os_panel_popup_live_and_after_popup_exit(self) -> None:
        boss, tm, tab1, _tab2, _w10, w11, _w12 = self._build_split_workspace()
        tab1.active_window = w11
        focused_os: list[int] = []

        # Create a floating os-panel popup in OS window 9 with kmux_caller_wid=11
        w_popup = _FakeWin(
            50,
            os_window_id=9,
            session_name='',
            user_vars={
                'kmux_ephemeral_panel': '1',
                'kmux_caller_wid': '11',
                'kmux_return_os_wid': '1',
            },
        )
        tab_popup = _FakeTab(900, [w_popup], session_name='')
        tm_popup = _FakeTM(9, [tab_popup], active_tab=tab_popup)
        boss.all_tab_managers.append(tm_popup)
        boss.os_window_map[9] = tm_popup
        boss.window_id_map[50] = w_popup
        boss.active_window = w_popup
        registry.register_pane(50, host='devbox', session='', pane_token='popup-tok-50', ctl_host='devbox')

        restored_os: list[int] = []
        with mock.patch.dict(sys.modules, _fake_fdt_focus(focused_os)), \
             mock.patch.object(ctl_server, '_can_use_os_panel', return_value=True), \
             mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=self._make_launcher(boss, 60)), \
             mock.patch.object(ctl_server.panel_proto, 'restore_focus_os_window', side_effect=lambda ow: restored_os.append(ow)), \
             mock.patch.object(ctl_server.shpool_state, 'sync_tab_bar_filter'):
            # Case A: Popup spawns --in-tab while alive, then popup exits immediately after
            res_a = ctl_server._op_launch(
                boss,
                'devbox',
                'overlay',
                {
                    'caller_token': 'popup-tok-50',
                    'caller_wid': 11,
                    'caller_wid_from_overlay': True,
                    'in_tab': True,
                    'cmd': ['nvim', 'a.py'],
                },
            )
            self.assertTrue(res_a['ok'])
            self.assertEqual(res_a['window_id'], 60)
            self.assertEqual(tab1._current_layout_name, 'stack')
            self.assertEqual(tab1.active_window.id, 60)
            self.assertEqual(focused_os, [1])

            # Floating popup exits right after spawning the overlay
            _simulate_kitty_close_window(boss, tab_popup, w_popup)
            self.assertEqual(restored_os, [1])
            # Originating tab STILL holds w60 in full-tab stack!
            self.assertEqual(tab1._current_layout_name, 'stack')
            self.assertEqual(tab1.active_window.id, 60)

            # Now nvim exits -> tab1 restores splits and focus to w11
            _simulate_kitty_close_window(boss, tab1, boss.window_id_map[60])
            self.assertEqual(tab1._current_layout_name, 'splits:split_axis=vertical')
            self.assertIs(tab1.active_window, w11)

            # Case B: Popup ALREADY exited before fire-and-forget RPC arrived (resolved via recent_panel_callers
            # even without caller_wid_from_overlay, AND via caller_wid_from_overlay with fresh unknown token!)
            res_b1 = ctl_server._op_launch(
                boss,
                'devbox',
                'overlay',
                {
                    'caller_token': 'popup-tok-50',
                    'in_tab': True,
                    'cmd': ['nvim', 'b.py'],
                },
            )
            self.assertTrue(res_b1['ok'])
            self.assertEqual(tab1._current_layout_name, 'stack')
            _simulate_kitty_close_window(boss, tab1, boss.window_id_map[res_b1['window_id']])
            self.assertEqual(tab1._current_layout_name, 'splits:split_axis=vertical')

            res_b2 = ctl_server._op_launch(
                boss,
                'devbox',
                'overlay',
                {
                    'caller_token': 'unregistered-external-popup',
                    'caller_wid': 11,
                    'caller_wid_from_overlay': True,
                    'in_tab': True,
                    'cmd': ['nvim', 'c.py'],
                },
            )
            self.assertTrue(res_b2['ok'])
            self.assertEqual(tab1._current_layout_name, 'stack')
            _simulate_kitty_close_window(boss, tab1, boss.window_id_map[res_b2['window_id']])
            self.assertEqual(tab1._current_layout_name, 'splits:split_axis=vertical')

            # Safety check: detached zmx caller without caller_wid_from_overlay is STILL rejected
            res_detached = ctl_server._op_launch(
                boss,
                'devbox',
                'overlay',
                {
                    'caller_session': 'kmux_w1_p99',
                    'caller_wid': 11,
                    'in_tab': True,
                    'cmd': ['nvim', 'd.py'],
                },
            )
            self.assertFalse(res_detached['ok'])

    def test_in_tab_preserves_already_zoomed_stack_layout_and_handles_nested_in_tab(self) -> None:
        boss, _tm, tab1, _tab2, w10, _w11, _w12 = self._build_split_workspace()

        # 1. Tab already zoomed (Cmd+Z -> stack) stays in stack after --in-tab exits
        tab1.goto_layout('stack')
        with mock.patch.dict(sys.modules, _fake_fdt_focus([])), \
             mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=self._make_launcher(boss, 30)), \
             mock.patch.object(ctl_server.shpool_state, 'sync_tab_bar_filter'):
            res1 = ctl_server._op_launch(
                boss, 'devbox', 'overlay',
                {'caller_session': 'kmux_w1_p1', 'in_tab': True, 'cmd': ['nvim']},
            )
        self.assertTrue(res1['ok'])
        st = ctl_server.get_in_tab_overlay_tab_state(tab1.id)
        assert st is not None
        self.assertFalse(st['switched_to_stack'])
        _simulate_kitty_close_window(boss, tab1, boss.window_id_map[30])
        self.assertEqual(tab1._current_layout_name, 'stack')
        self.assertIs(tab1.active_window, w10)

        # 2. Nested --in-tab overlays: inner exit keeps stack & focuses outer; outer exit restores splits
        tab1.goto_layout('splits:split_axis=vertical')
        with mock.patch.dict(sys.modules, _fake_fdt_focus([])), \
             mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=self._make_launcher(boss, 40)), \
             mock.patch.object(ctl_server.shpool_state, 'sync_tab_bar_filter'):
            r_outer = ctl_server._op_launch(
                boss, 'devbox', 'overlay',
                {'caller_session': 'kmux_w1_p1', 'in_tab': True, 'ephemeral': True, 'cmd': ['nvim']},
            )
            w_outer = boss.window_id_map[r_outer['window_id']]
            outer_ident = registry.get_pane_identity(w_outer.id)
            assert outer_ident is not None
            r_inner = ctl_server._op_launch(
                boss, 'devbox', 'overlay',
                {'caller_token': outer_ident['pane_token'], 'in_tab': True, 'ephemeral': True, 'cmd': ['less']},
            )
            w_inner = boss.window_id_map[r_inner['window_id']]

        self.assertEqual(tab1._current_layout_name, 'stack')
        self.assertIs(tab1.active_window, w_inner)

        # Inner closes -> stays in stack on outer
        _simulate_kitty_close_window(boss, tab1, w_inner)
        self.assertEqual(tab1._current_layout_name, 'stack')
        self.assertIs(tab1.active_window, w_outer)

        # Outer closes -> restores splits and original pane w10
        _simulate_kitty_close_window(boss, tab1, w_outer)
        self.assertEqual(tab1._current_layout_name, 'splits:split_axis=vertical')
        self.assertIs(tab1.active_window, w10)

    def test_in_tab_launch_failure_rolls_back_layout_and_enabled_layouts(self) -> None:
        boss, _tm, tab1, _tab2, _w10, _w11, _w12 = self._build_split_workspace()
        tab1.enabled_layouts = ['splits:split_axis=vertical']  # 'stack' not enabled initially

        with mock.patch.object(ctl_server, '_invoke_kitty_launch', return_value=None), \
             mock.patch.object(ctl_server.shpool_state, 'sync_tab_bar_filter'):
            res = ctl_server._op_launch(
                boss, 'devbox', 'overlay',
                {'caller_session': 'kmux_w1_p1', 'in_tab': True, 'cmd': ['nvim']},
            )
        self.assertTrue(res['ok'])
        self.assertIsNone(res['window_id'])
        self.assertEqual(tab1._current_layout_name, 'splits:split_axis=vertical')
        self.assertEqual(tab1.enabled_layouts, ['splits:split_axis=vertical'])

    def test_in_tab_pop_to_new_tab_and_toggle_float_restore_originating_splits(self) -> None:
        boss, tm, tab1, _tab2, w10, _w11, _w12 = self._build_split_workspace()
        focused_os: list[int] = []

        with mock.patch.dict(sys.modules, _fake_fdt_focus(focused_os)), \
             mock.patch.object(ctl_server, '_can_use_os_panel', return_value=True), \
             mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=self._make_launcher(boss, 70)), \
             mock.patch.object(ctl_server.shpool_state, 'sync_tab_bar_filter'):
            res = ctl_server._op_launch(
                boss, 'devbox', 'overlay',
                {'caller_session': 'kmux_w1_p1', 'in_tab': True, 'cmd': ['nvim']},
            )
        self.assertTrue(res['ok'])
        w70 = boss.window_id_map[70]
        self.assertEqual(tab1._current_layout_name, 'stack')

        # Break overlay into a new tab -> tab1 immediately restores splits & focus, marker cleared
        new_tab = tm.new_tab(empty_tab=True)
        with mock.patch.dict(sys.modules, _fake_fdt_focus(focused_os)), \
             mock.patch.object(actions_transfer, '_mark_all_tab_bars_dirty'), \
             mock.patch.object(actions_transfer.ws_sync, 'schedule_save'):
            actions_transfer._pop_overlay_to_tab(boss, tab1, w70, tm, new_tab)

        self.assertEqual(tab1._current_layout_name, 'splits:split_axis=vertical')
        self.assertIs(tab1.active_window, w10)
        self.assertNotIn('kmux_in_tab_overlay', w70.user_vars)
        self.assertIsNone(ctl_server.get_in_tab_overlay_tab_state(tab1.id))

        # Toggle float out of --in-tab -> tab1 restores splits; toggle float back -> re-enters --in-tab
        with mock.patch.dict(sys.modules, _fake_fdt_focus(focused_os)), \
             mock.patch.object(ctl_server, '_can_use_os_panel', return_value=True), \
             mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=self._make_launcher(boss, 80)), \
             mock.patch.object(ctl_server.shpool_state, 'sync_tab_bar_filter'):
            res2 = ctl_server._op_launch(
                boss, 'devbox', 'overlay',
                {'caller_session': 'kmux_w1_p1', 'in_tab': True, 'cmd': ['nvim']},
            )
        self.assertTrue(res2['ok'])
        w80 = boss.window_id_map[80]
        self.assertEqual(tab1._current_layout_name, 'stack')

        panel_tab_new = _FakeTab(950, [], session_name='')
        panel_tm_new = _FakeTM(55, [panel_tab_new], active_tab=panel_tab_new)
        panel_tm_new.new_tab = lambda empty_tab=True: panel_tab_new  # type: ignore[assignment]

        def fake_add_os_panel(_lsc):
            boss.os_window_map[55] = panel_tm_new
            boss.all_tab_managers.append(panel_tm_new)
            return 55

        boss.add_os_panel = fake_add_os_panel
        fake_launch_mod = types.ModuleType('kitty.launch')
        fake_launch_mod.layer_shell_config_from_panel_opts = lambda opts: opts
        extra = _fake_fdt_focus(focused_os)
        extra['kitty.launch'] = fake_launch_mod

        with mock.patch.dict(sys.modules, extra), \
             mock.patch.object(ctl_server, '_can_use_os_panel', return_value=True), \
             mock.patch.object(
                 ctl_server.panel_proto,
                 'compute_centered_panel_placement',
                 return_value=(1, {'edge': 'center-sized'}),
             ), \
             mock.patch.object(actions_transfer.telemetry, 'apply_tab_bar_visibility_for_tm'), \
             mock.patch.object(actions_transfer, '_mark_all_tab_bars_dirty'):
            actions_transfer.handle_toggle_overlay_float([], 80, boss, w80, tab1)

        # After floating out, tab1 is back in splits and w80 keeps kmux_in_tab_overlay='1'
        self.assertEqual(tab1._current_layout_name, 'splits:split_axis=vertical')
        self.assertEqual(w80.user_vars.get('kmux_in_tab_overlay'), '1')
        self.assertEqual(w80.user_vars.get('kmux_ephemeral_panel'), '1')

        # Toggle float back -> re-docks into tab1 in full-tab stack mode!
        with mock.patch.dict(sys.modules, extra), \
             mock.patch.object(actions_transfer, '_mark_all_tab_bars_dirty'):
            actions_transfer.handle_toggle_overlay_float([], 80, boss, w80, panel_tab_new)

        self.assertEqual(tab1._current_layout_name, 'stack')
        self.assertIs(tab1.active_window, w80)
        _simulate_kitty_close_window(boss, tab1, w80)
        self.assertEqual(tab1._current_layout_name, 'splits:split_axis=vertical')
        self.assertIs(tab1.active_window, w10)

    def test_in_tab_reaper_restores_tab_if_window_vanished_without_removal_hook(self) -> None:
        boss, _tm, tab1, _tab2, w10, _w11, _w12 = self._build_split_workspace()
        with mock.patch.dict(sys.modules, _fake_fdt_focus([])), \
             mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=self._make_launcher(boss, 90)), \
             mock.patch.object(ctl_server.shpool_state, 'sync_tab_bar_filter'):
            res = ctl_server._op_launch(
                boss, 'devbox', 'overlay',
                {'caller_session': 'kmux_w1_p1', 'in_tab': True, 'cmd': ['nvim']},
            )
        self.assertTrue(res['ok'])
        w90 = boss.window_id_map[90]
        self.assertEqual(tab1._current_layout_name, 'stack')

        # Simulate abnormal vanish (removed from window_id_map without actions_on_removal firing)
        boss.window_id_map.pop(90, None)
        tab1.remove_window(w90)
        reaped = ctl_server.reap_stale_in_tab_overlays(boss)
        self.assertEqual(reaped, 1)
        self.assertEqual(tab1._current_layout_name, 'splits:split_axis=vertical')
        self.assertIs(tab1.active_window, w10)

    def test_in_tab_manual_unstack_and_focus_move_does_not_yank_focus_on_close(self) -> None:
        boss, _tm, tab1, _tab2, w10, w11, _w12 = self._build_split_workspace()
        with mock.patch.dict(sys.modules, _fake_fdt_focus([])), \
             mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=self._make_launcher(boss, 95)), \
             mock.patch.object(ctl_server.shpool_state, 'sync_tab_bar_filter'):
            res = ctl_server._op_launch(
                boss, 'devbox', 'overlay',
                {'caller_session': 'kmux_w1_p1', 'in_tab': True, 'cmd': ['nvim']},
            )
        self.assertTrue(res['ok'])
        w95 = boss.window_id_map[95]
        # User manually unstacks (e.g. Cmd+J) and focuses sibling pane w11
        tab1.goto_layout('splits:split_axis=vertical')
        tab1.set_active_window(w11)
        # Overlay closes while unfocused -> focus stays on w11 (not yanked back to w10)
        _simulate_kitty_close_window(boss, tab1, w95)
        self.assertEqual(tab1._current_layout_name, 'splits:split_axis=vertical')
        self.assertIs(tab1.active_window, w11)

    def test_in_tab_pop_to_same_tab_split_keeps_focus_on_popped_pane(self) -> None:
        boss, tm, tab1, _tab2, w10, _w11, _w12 = self._build_split_workspace()
        tab1.enabled_layouts = ['splits:split_axis=vertical']
        with mock.patch.dict(sys.modules, _fake_fdt_focus([])), \
             mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=self._make_launcher(boss, 96)), \
             mock.patch.object(ctl_server.shpool_state, 'sync_tab_bar_filter'):
            res = ctl_server._op_launch(
                boss, 'devbox', 'overlay',
                {'caller_session': 'kmux_w1_p1', 'in_tab': True, 'cmd': ['nvim']},
            )
        self.assertTrue(res['ok'])
        w96 = boss.window_id_map[96]
        self.assertEqual(tab1._current_layout_name, 'stack')

        with mock.patch.dict(sys.modules, _fake_fdt_focus([])), \
             mock.patch.object(actions_transfer, '_mark_all_tab_bars_dirty'), \
             mock.patch.object(actions_transfer.ws_sync, 'schedule_save'):
            actions_transfer._pop_overlay_to_tab(
                boss, tab1, w96, tm, tab1, next_to=w10, horizontal=True, after=True
            )
        self.assertEqual(tab1._current_layout_name, 'splits:split_axis=vertical')
        self.assertEqual(tab1.enabled_layouts, ['splits:split_axis=vertical'])
        self.assertIs(tab1.active_window, w96)
        self.assertNotIn('kmux_in_tab_overlay', w96.user_vars)
        self.assertIsNone(ctl_server.get_in_tab_overlay_tab_state(tab1.id))

    def test_in_tab_wait_blocks_and_returns_exit_code_while_restoring_tab(self) -> None:
        boss, _tm, tab1, _tab2, w10, _w11, _w12 = self._build_split_workspace()
        wait_tok = 'wait-in-tab-1'
        waiter = ctl_server._Waiter(wait_tok)
        with ctl_server._LOCK:
            ctl_server._STORE.waiters[wait_tok] = waiter

        with mock.patch.dict(sys.modules, _fake_fdt_focus([])), \
             mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=self._make_launcher(boss, 97)), \
             mock.patch.object(ctl_server.shpool_state, 'sync_tab_bar_filter'):
            res = ctl_server._op_launch(
                boss, 'devbox', 'overlay',
                {'caller_session': 'kmux_w1_p1', 'in_tab': True, 'wait': True, 'cmd': ['nvim']},
                wait_token=wait_tok,
            )
        self.assertTrue(res['ok'])
        w97 = boss.window_id_map[97]
        w97.child_exit_code = 3
        w97.child_died = True
        self.assertEqual(tab1._current_layout_name, 'stack')

        _simulate_kitty_close_window(boss, tab1, w97)
        self.assertTrue(waiter.event.is_set())
        self.assertEqual(waiter.exit_code, 3)
        self.assertEqual(tab1._current_layout_name, 'splits:split_axis=vertical')
        self.assertIs(tab1.active_window, w10)

    def test_tab_bar_suppresses_spurious_zoom_badge_during_temporary_in_tab_stack(self) -> None:
        try:
            from kitty_mux import tab_bar
        except ImportError:
            self.skipTest('requires Kitty runtime for tab_bar')

        boss, _tm, tab1, _tab2, _w10, _w11, _w12 = self._build_split_workspace()
        with mock.patch.dict(sys.modules, _fake_fdt_focus([])), \
             mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=self._make_launcher(boss, 98)), \
             mock.patch.object(ctl_server.shpool_state, 'sync_tab_bar_filter'):
            ctl_server._op_launch(
                boss, 'devbox', 'overlay',
                {'caller_session': 'kmux_w1_p1', 'in_tab': True, 'cmd': ['nvim']},
            )
        tbd = types.SimpleNamespace(
            tab_id=tab1.id,
            title='drawer',
            layout_name='stack',
            num_windows=3,
            needs_attention=False,
        )
        snap = {'overlay_tab_ids': {tab1.id}, 'agent_status_by_wid': {}}
        with mock.patch.object(tab_bar, 'get_boss', return_value=boss):
            summary = tab_bar._tab_summary(tbd, snapshot=snap)
        self.assertTrue(summary['has_overlay'])
        self.assertFalse(summary['is_zoomed'])

        # If tab was ALREADY zoomed before --in-tab, is_zoomed stays True!
        _simulate_kitty_close_window(boss, tab1, boss.window_id_map[98])
        tab1.goto_layout('stack')
        with mock.patch.dict(sys.modules, _fake_fdt_focus([])), \
             mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=self._make_launcher(boss, 99)), \
             mock.patch.object(ctl_server.shpool_state, 'sync_tab_bar_filter'):
            ctl_server._op_launch(
                boss, 'devbox', 'overlay',
                {'caller_session': 'kmux_w1_p1', 'in_tab': True, 'cmd': ['nvim']},
            )
        with mock.patch.object(tab_bar, 'get_boss', return_value=boss):
            summary2 = tab_bar._tab_summary(tbd, snapshot=snap)
        self.assertTrue(summary2['has_overlay'])
        self.assertTrue(summary2['is_zoomed'])


if __name__ == '__main__':
    unittest.main()
