"""Unit and integration tests for SSH tunnel latency degradation detection and sysstat tab-bar display."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
from typing import Any
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: F401,E402

from kitty_mux import config as mux_config
from kitty_mux import ctl_server
from kitty_mux import manifest
from kitty_mux import mux_bridge
from kitty_mux import mux_proto
from kitty_mux import plugins as mux_plugins
from kitty_mux import telemetry


def _import_tab_bar_with_stubs() -> Any:
    """Import `kitty_mux.tab_bar` safely under system Python (outside Kitty)."""
    if 'kitty.fast_data_types' not in sys.modules or 'kitty.tab_bar' not in sys.modules:
        fake_kitty = sys.modules.get('kitty') or types.ModuleType('kitty')
        fake_kitty.__path__ = []  # type: ignore[attr-defined]
        fake_fdt = types.ModuleType('kitty.fast_data_types')
        fake_fdt.Screen = object  # type: ignore[attr-defined]
        fake_fdt.get_boss = lambda: None  # type: ignore[attr-defined]
        fake_fdt.add_timer = lambda _cb, _iv, _rep: 1  # type: ignore[attr-defined]
        fake_fdt.remove_timer = lambda _tid: None  # type: ignore[attr-defined]
        fake_tb = types.ModuleType('kitty.tab_bar')
        fake_tb.DrawData = object  # type: ignore[attr-defined]
        fake_tb.ExtraData = object  # type: ignore[attr-defined]
        fake_tb.TabBarData = object  # type: ignore[attr-defined]
        fake_tb.as_rgb = lambda v: int(v)  # type: ignore[attr-defined]
        fake_kitty.fast_data_types = fake_fdt  # type: ignore[attr-defined]
        fake_kitty.tab_bar = fake_tb  # type: ignore[attr-defined]
        sys.modules.setdefault('kitty', fake_kitty)
        sys.modules.setdefault('kitty.fast_data_types', fake_fdt)
        sys.modules.setdefault('kitty.tab_bar', fake_tb)
    return importlib.import_module('kitty_mux.tab_bar')


_SLOW_PING_RELAY_SCRIPT = r"""
import json, os, struct, sys, time

HDR = struct.Struct('>IBBI')
DELAY_MS = int(sys.argv[1]) if len(sys.argv) > 1 else 0
EVERY_N = int(sys.argv[2]) if len(sys.argv) > 2 else 1

stdin = sys.stdin.buffer
stdout = sys.stdout.buffer

def write_f(sid, mt, payload=b''):
    stdout.write(HDR.pack(sid, mt, 0, len(payload)) + payload)
    stdout.flush()

def read_exact(n):
    buf = bytearray()
    while len(buf) < n:
        ch = stdin.read(n - len(buf))
        if not ch:
            return None
        buf.extend(ch)
    return bytes(buf)

ping_count = 0
while True:
    hdr = read_exact(10)
    if hdr is None:
        break
    sid, mt, fl, plen = HDR.unpack(hdr)
    payload = read_exact(plen) if plen else b''
    if payload is None:
        break
    if mt == 1:  # HELLO
        write_f(0, 2, json.dumps({
            'version': 1, 'server_pid': os.getpid(), 'caps': ['rpc'], 'boot_id': 'test-boot',
        }).encode())
    elif mt == 3:  # PING
        ping_count += 1
        if DELAY_MS > 0 and (ping_count % max(1, EVERY_N) == 0):
            time.sleep(DELAY_MS / 1000.0)
        write_f(0, 4, payload)
    elif mt == 0x10:  # ATTACH
        req = json.loads(payload.decode())
        write_f(sid, 0x11, json.dumps({'session': req.get('session', 's1'), 'reconnected': False}).encode())
    elif mt == 0x17:  # DETACH
        break
    elif mt == 0x0A:  # SHUTDOWN
        break
"""


class TestLatencyMonitor(unittest.TestCase):
    def test_healthy_samples_report_ok(self) -> None:
        mon = mux_bridge.LatencyMonitor()
        t = 100.0
        for rtt in (33, 35, 31, 42, 34):
            mon.record_rtt(rtt, now=t)
            t += 0.22
        snap = mon.snapshot(now=t)
        self.assertEqual(snap['health'], 'ok')
        self.assertEqual(snap['p50_ms'], 34)
        self.assertEqual(snap['p90_ms'], 35)
        self.assertEqual(snap['baseline_ms'], 33)
        self.assertEqual(snap['missed_pings'], 0)

    def test_single_isolated_spike_does_not_false_alarm(self) -> None:
        mon = mux_bridge.LatencyMonitor()
        t = 100.0
        # Burst 1: one transient 320ms blip
        for rtt in (34, 320, 35, 33, 36):
            mon.record_rtt(rtt, now=t)
            t += 0.22
        snap1 = mon.snapshot(now=t)
        self.assertEqual(snap1['health'], 'ok')
        self.assertEqual(snap1['p90_ms'], 36)

        # Burst 2 (6s later): all clean
        t += 6.0
        for rtt in (34, 35, 33, 36, 34):
            mon.record_rtt(rtt, now=t)
            t += 0.22
        snap2 = mon.snapshot(now=t)
        self.assertEqual(snap2['health'], 'ok')
        self.assertEqual(snap2['p90_ms'], 36)
        self.assertEqual(snap2['max_ms'], 320)

    def test_periodic_stalls_across_two_bursts_confirm_degraded(self) -> None:
        mon = mux_bridge.LatencyMonitor()
        t = 100.0
        # Burst 1 hits one 320ms stall
        for rtt in (35, 38, 320, 42, 36):
            mon.record_rtt(rtt, now=t)
            t += 0.22
        self.assertEqual(mon.snapshot(now=t)['health'], 'ok')

        # Burst 2 (6s later) hits another 290ms stall -> 2nd-highest of 10 is 290ms
        t += 6.0
        for rtt in (34, 290, 38, 36, 35):
            mon.record_rtt(rtt, now=t)
            t += 0.22
        snap = mon.snapshot(now=t)
        self.assertEqual(snap['health'], 'degraded')
        self.assertEqual(snap['p50_ms'], 36)
        self.assertEqual(snap['p90_ms'], 290)
        self.assertEqual(snap['baseline_ms'], 35)

    def test_steady_elevated_and_recovery_to_ok(self) -> None:
        mon = mux_bridge.LatencyMonitor()
        t = 100.0
        for rtt in (160, 175, 165, 170, 168):
            mon.record_rtt(rtt, now=t)
            t += 0.22
        snap_el = mon.snapshot(now=t)
        self.assertEqual(snap_el['health'], 'elevated')
        self.assertEqual(snap_el['p50_ms'], 168)
        self.assertEqual(snap_el['p90_ms'], 170)

        # Two clean bursts push old elevated samples out of the 10-sample eval window
        t += 10.0
        for rtt in (34, 35, 33, 36, 34, 35, 33, 36, 34, 35):
            mon.record_rtt(rtt, now=t)
            t += 0.22
        snap_ok = mon.snapshot(now=t)
        self.assertEqual(snap_ok['health'], 'ok')
        self.assertEqual(snap_ok['p90_ms'], 36)

    def test_timeout_marks_degraded_and_clears_on_recovery(self) -> None:
        mon = mux_bridge.LatencyMonitor()
        mon.record_rtt(35, now=10.0)
        mon.record_rtt(34, now=11.0)
        mon.record_timeout(5000, now=20.0)
        snap = mon.snapshot(now=20.0)
        self.assertEqual(snap['health'], 'degraded')
        self.assertEqual(snap['missed_pings'], 1)
        self.assertEqual(snap['ping_timeout_ms'], 5000)
        self.assertIsNone(snap['last_rtt_ms'])

        mon.record_rtt(36, now=25.0)
        snap2 = mon.snapshot(now=25.0)
        self.assertEqual(snap2['health'], 'ok')
        self.assertEqual(snap2['missed_pings'], 0)

    def test_is_spike_relative_and_lan_floor(self) -> None:
        mon = mux_bridge.LatencyMonitor()
        for i in range(5):
            mon.record_rtt(35, now=10.0 + i)
        # 35 * 2.5 = 88 -> 95ms triggers relative spike confirm burst
        self.assertTrue(mon.is_spike(95, now=16.0))
        self.assertFalse(mon.is_spike(60, now=16.0))

        # Ultra-low 5ms LAN baseline should NOT treat 15ms as a spike
        lan = mux_bridge.LatencyMonitor()
        for i in range(5):
            lan.record_rtt(5, now=10.0 + i)
        self.assertFalse(lan.is_spike(15, now=16.0))
        self.assertTrue(lan.is_spike(120, now=16.0))

    def test_reset_returns_unknown(self) -> None:
        mon = mux_bridge.LatencyMonitor()
        mon.record_rtt(300, now=10.0)
        mon.record_rtt(320, now=11.0)
        self.assertEqual(mon.snapshot(now=12.0)['health'], 'degraded')
        mon.reset()
        snap = mon.snapshot(now=13.0)
        self.assertEqual(snap['health'], 'unknown')
        self.assertEqual(snap['sample_count'], 0)


class TestLatencyConfigAndTelemetry(unittest.TestCase):
    def setUp(self) -> None:
        telemetry._TELEMETRY.clear()
        telemetry._TUNNEL_LATENCY.clear()

    def tearDown(self) -> None:
        telemetry._TELEMETRY.clear()
        telemetry._TUNNEL_LATENCY.clear()

    def test_config_coerces_latency_options_and_statusbar_mode(self) -> None:
        self.assertEqual(mux_config.ssh_latency_mode({'statusbar': {}}), 'degraded')
        self.assertEqual(mux_config.ssh_latency_mode({'statusbar': {'ssh_latency': 'always'}}), 'always')
        self.assertEqual(mux_config.ssh_latency_mode({'statusbar': {'ssh_latency': 'off'}}), 'off')
        self.assertEqual(mux_config.ssh_latency_mode({'statusbar': {'ssh_latency': 'bogus'}}), 'degraded')

        fake_cfg = {
            'statusbar': {'host_aliases': {'box.example.com': 'devbox'}},
            'transport': {
                'mux': {
                    'latency_warn_ms': 100,
                    'latency_degraded_ms': 220,
                    'latency_spike_ratio': 3.0,
                    'latency_burst_interval': 45.0,
                    'latency_notify': False,
                    'latency_notify_cooldown': 600.0,
                    'devbox': {
                        'latency_warn_ms': 150,
                        'latency_notify': True,
                    },
                },
            },
        }
        with mock.patch.object(mux_config, 'load_config', return_value=fake_cfg):
            opts = mux_config.resolve_mux_tunnel_options('box.example.com')
        self.assertEqual(opts['latency_warn_ms'], 150)
        self.assertEqual(opts['latency_degraded_ms'], 220)
        self.assertEqual(opts['latency_spike_ratio'], 3.0)
        self.assertEqual(opts['latency_burst_interval'], 45.0)
        self.assertIs(opts['latency_notify'], True)
        self.assertEqual(opts['latency_notify_cooldown'], 600.0)

    def test_telemetry_version_and_reload_roundtrip(self) -> None:
        with mock.patch.object(mux_config, 'ssh_latency_mode', return_value='degraded'):
            v0 = telemetry.get_telemetry_version()
            self.assertTrue(telemetry.update_host_tunnel_latency('devbox', {
                'health': 'ok', 'p50_ms': 34, 'p90_ms': 38, 'last_rtt_ms': 34,
            }))
            v1 = telemetry.get_telemetry_version()
            self.assertGreater(v1, v0)

            # Harmless healthy RTT jitter must NOT bump telemetry version under 'degraded' mode
            self.assertFalse(telemetry.update_host_tunnel_latency('devbox', {
                'health': 'ok', 'p50_ms': 36, 'p90_ms': 41, 'last_rtt_ms': 36,
            }))
            self.assertEqual(telemetry.get_telemetry_version(), v1)

            # Transition to degraded MUST bump version
            self.assertTrue(telemetry.update_host_tunnel_latency('devbox', {
                'health': 'degraded', 'p50_ms': 38, 'p90_ms': 320, 'last_rtt_ms': 320,
            }))
            self.assertGreater(telemetry.get_telemetry_version(), v1)

        snap = telemetry.export_reload_state()
        telemetry._TUNNEL_LATENCY.clear()
        self.assertIsNone(telemetry.get_host_tunnel_latency('devbox'))
        telemetry.import_reload_state(snap)
        restored = telemetry.get_host_tunnel_latency('devbox')
        self.assertIsNotNone(restored)
        assert restored is not None
        self.assertEqual(restored['health'], 'degraded')
        self.assertEqual(restored['p90_ms'], 320)

    def test_poll_bridge_tunnel_latencies_updates_and_clears(self) -> None:
        fake_status = {
            'tunnels': [{
                'host': 'devbox',
                'state': 'connected',
                'last_rtt_ms': 280,
                'latency': {
                    'last_rtt_ms': 280, 'p50_ms': 36, 'p90_ms': 280,
                    'max_ms': 280, 'baseline_ms': 34, 'sample_count': 10,
                    'missed_pings': 0, 'ping_timeout_ms': 0, 'health': 'degraded',
                },
            }],
        }
        with mock.patch.object(mux_bridge, 'query_bridge_status', return_value=fake_status):
            self.assertTrue(telemetry._poll_bridge_tunnel_latencies(['devbox']))
        got = telemetry.get_host_tunnel_latency('devbox')
        self.assertIsNotNone(got)
        assert got is not None
        self.assertEqual(got['health'], 'degraded')
        self.assertEqual(got['p90_ms'], 280)

        # Disconnected tunnel clears cached latency
        with mock.patch.object(mux_bridge, 'query_bridge_status', return_value={'tunnels': []}):
            self.assertTrue(telemetry._poll_bridge_tunnel_latencies(['devbox']))
        self.assertIsNone(telemetry.get_host_tunnel_latency('devbox'))


class TestCtlServerAndTabBarRendering(unittest.TestCase):
    def setUp(self) -> None:
        telemetry._TELEMETRY.clear()
        telemetry._TUNNEL_LATENCY.clear()

    def tearDown(self) -> None:
        telemetry._TELEMETRY.clear()
        telemetry._TUNNEL_LATENCY.clear()

    def test_ctl_server_latency_degraded_signal_updates_telemetry_and_notifies(self) -> None:
        boss = types.SimpleNamespace(window_id_map={})
        payload = json.dumps({
            'host': 'box.example.com',
            'last_rtt_ms': 340,
            'p50_ms': 36,
            'p90_ms': 340,
            'baseline_ms': 34,
            'sample_count': 10,
            'missed_pings': 0,
            'ping_timeout_ms': 0,
            'health': 'degraded',
        })
        with mock.patch.object(mux_config, 'display_host_alias', return_value='devbox'), \
             mock.patch.object(mux_plugins, 'mark_tab_bars_dirty') as dirty_mock, \
             mock.patch.object(mux_plugins, 'notify') as notify_mock:
            res = ctl_server._op_signal(boss, 'local', {'window_id': 0, 'kind': 'latency_degraded', 'payload': payload})
        self.assertTrue(res['ok'])
        self.assertEqual(res['host'], 'box.example.com')
        dirty_mock.assert_called_once_with(boss)
        notify_mock.assert_called_once()
        title, body = notify_mock.call_args[0][1], notify_mock.call_args[0][2]
        self.assertIn('devbox', title)
        self.assertIn('p50 36ms', body)
        self.assertIn('p90 340ms', body)
        lat = telemetry.get_host_tunnel_latency('box.example.com')
        self.assertIsNotNone(lat)
        assert lat is not None
        self.assertEqual(lat['health'], 'degraded')

        # Local host is rejected
        res_local = ctl_server._op_signal(boss, 'local', {'window_id': 0, 'kind': 'latency_degraded', 'payload': json.dumps({'host': 'local'})})
        self.assertFalse(res_local['ok'])

    def test_tab_bar_sysstat_pill_appends_latency_only_when_configured(self) -> None:
        tb = _import_tab_bar_with_stubs()
        metrics = {'ok': True, 'cpu_pct': 12, 'ram_pct': 45, 'disk_pct': 30}

        # Default 'degraded' mode hides healthy latency
        ok_lat = {'health': 'ok', 'p50_ms': 34, 'p90_ms': 40, 'last_rtt_ms': 35}
        segs_ok, bg = tb._build_sysstat_pill(metrics, ok_lat, latency_mode='degraded')
        self.assertEqual(bg, tb.C_SURFACE1)
        self.assertNotIn(tb.ICON_LATENCY, ''.join(s[0] for s in segs_ok))

        # 'always' mode shows healthy latency subtly
        segs_always, _ = tb._build_sysstat_pill(metrics, ok_lat, latency_mode='always')
        self.assertIn(f'{tb.ICON_LATENCY} 34ms', ''.join(s[0] for s in segs_always))
        self.assertEqual(segs_always[-1][1], tb.C_TEXT)
        self.assertFalse(segs_always[-1][2])

        # Elevated spiking shows yellow bold p50/p90
        el_lat = {'health': 'elevated', 'p50_ms': 38, 'p90_ms': 185, 'last_rtt_ms': 185}
        segs_el, _ = tb._build_sysstat_pill(metrics, el_lat, latency_mode='degraded')
        self.assertEqual(segs_el[-1], (f'{tb.ICON_LATENCY} 38/185ms', tb.C_YELLOW, True))
        self.assertEqual(tb._build_latency_segment(el_lat, latency_mode='degraded')[1], 70)

        # Degraded spiking shows red bold p50/p90 and high evict rank
        deg_lat = {'health': 'degraded', 'p50_ms': 38, 'p90_ms': 380, 'last_rtt_ms': 380}
        segs_deg, _ = tb._build_sysstat_pill(metrics, deg_lat, latency_mode='degraded')
        self.assertEqual(segs_deg[-1], (f'{tb.ICON_LATENCY} 38/380ms', tb.C_RED, True))
        self.assertEqual(tb._build_latency_segment(deg_lat, latency_mode='degraded')[1], 85)

        # Degraded steady shows single ms value
        deg_steady = {'health': 'degraded', 'p50_ms': 310, 'p90_ms': 340, 'last_rtt_ms': 330}
        segs_st, _ = tb._build_sysstat_pill(metrics, deg_steady, latency_mode='degraded')
        self.assertEqual(segs_st[-1], (f'{tb.ICON_LATENCY} 340ms', tb.C_RED, True))

        # Ping timeout renders even when remote metrics are missing
        to_lat = {'health': 'degraded', 'missed_pings': 1, 'ping_timeout_ms': 5000}
        segs_to, _ = tb._build_sysstat_pill(None, to_lat, latency_mode='degraded')
        self.assertEqual(segs_to[-1], (f'{tb.ICON_LATENCY} >5s', tb.C_RED, True))

        # 'off' mode hides even degraded latency
        segs_off, _ = tb._build_sysstat_pill(metrics, deg_lat, latency_mode='off')
        self.assertNotIn(tb.ICON_LATENCY, ''.join(s[0] for s in segs_off))


class TestBridgeLiveLatencyDetection(unittest.TestCase):
    def test_bridge_detects_degraded_ping_latency_and_signals_kitty(self) -> None:
        with tempfile.TemporaryDirectory(prefix='km-lat-', dir='/tmp') as td:
            sock_path = os.path.join(td, 'bridge.sock')
            ctl_sock_path = os.path.join(td, f'kmux-ctl-{os.getpid()}-local.sock')
            relay_py = os.path.join(td, 'slow_relay.py')
            with open(relay_py, 'w', encoding='utf-8') as f:
                f.write(_SLOW_PING_RELAY_SCRIPT)

            received_signals: list[dict[str, Any]] = []
            sig_ev = threading.Event()
            srv_stop = threading.Event()
            ctl_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            ctl_srv.bind(ctl_sock_path)
            ctl_srv.listen(4)
            ctl_srv.settimeout(0.2)

            def _accept_ctl() -> None:
                while not srv_stop.is_set():
                    try:
                        conn, _ = ctl_srv.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    with conn:
                        data = conn.recv(8192)
                        for ln in data.splitlines():
                            if ln.strip():
                                received_signals.append(json.loads(ln.decode('utf-8')))
                                sig_ev.set()
                        conn.sendall(b'{"ok":true}\n')

            ctl_thr = threading.Thread(target=_accept_ctl, daemon=True)
            ctl_thr.start()

            fake_opts = {
                'ping_interval': 0.12,
                'ping_timeout': 1.5,
                'latency_warn_ms': 60,
                'latency_degraded_ms': 110,
                'latency_burst_interval': 60.0,
                'latency_notify': True,
                'latency_notify_cooldown': 300.0,
            }
            bridge = mux_bridge.MuxBridge(
                sock_path,
                ping_interval=0.12,
                ping_timeout=1.5,
                host_idle_secs=10.0,
                bridge_idle_secs=30.0,
                relay_cmd_override=[manifest.PYTHON_BIN, relay_py, '140', '2'],
            )
            with mock.patch.object(mux_config, 'resolve_mux_tunnel_options', return_value=fake_opts), \
                 mock.patch.object(mux_bridge.paths, 'state_dir', return_value=td):
                t = threading.Thread(target=lambda: asyncio.run(bridge.serve()), daemon=True)
                t.start()
                deadline = time.monotonic() + 3.0
                while not os.path.exists(sock_path) and time.monotonic() < deadline:
                    time.sleep(0.02)

                c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    c.connect(sock_path)
                    c.sendall(mux_proto.encode_json_frame(1, mux_proto.MSG_ATTACH, {
                        'host': 'devbox',
                        'session': 's1',
                        'cols': 80,
                        'rows': 24,
                        'kitty_window_id': 42,
                        'local_ctl_sock': ctl_sock_path,
                    }))
                    # Wait for ATTACH_OK
                    c.settimeout(3.0)
                    buf = bytearray()
                    attached = False
                    while not attached:
                        ch = c.recv(4096)
                        if not ch:
                            break
                        buf.extend(ch)
                        for _sid, mt, _fl, _pl in mux_proto.drain_frames(buf):
                            if mt == mux_proto.MSG_ATTACH_OK:
                                attached = True
                    self.assertTrue(attached)

                    # Wait for degraded latency notification signal
                    self.assertTrue(sig_ev.wait(timeout=5.0), 'expected latency_degraded signal')
                    st = mux_bridge.query_bridge_status(sock_path)
                    self.assertIsNotNone(st)
                    assert st is not None
                    lat = st['tunnels'][0]['latency']
                    self.assertEqual(lat['health'], 'degraded')
                    self.assertGreaterEqual(lat['p90_ms'], 110)

                    # Confirm signal payload and cooldown (should only notify once)
                    time.sleep(0.4)
                    lat_sigs = [s for s in received_signals if s.get('kind') == 'latency_degraded']
                    self.assertEqual(len(lat_sigs), 1)
                    pl = json.loads(lat_sigs[0]['payload'])
                    self.assertEqual(pl['host'], 'devbox')
                    self.assertEqual(pl['health'], 'degraded')
                    self.assertGreaterEqual(pl['p90_ms'], 110)
                finally:
                    c.close()
                    mux_bridge.notify_bridge_control(mux_proto.MSG_SHUTDOWN, {}, sock_path=sock_path)
                    t.join(timeout=3.0)
                    srv_stop.set()
                    ctl_srv.close()
                    ctl_thr.join(timeout=2.0)
                    if os.path.exists(ctl_sock_path):
                        os.unlink(ctl_sock_path)


if __name__ == '__main__':
    unittest.main()
