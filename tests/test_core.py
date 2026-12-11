import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

import charts
import netmon_core as core
from speedcheck import SpeedResult


def ok(ts=None, d=80.0, u=9.0):
    return SpeedResult(ts or datetime.now(), d, u)


def fail(msg="download failed: HTTP 403", rate=False, retry=0):
    return SpeedResult(datetime.now(), error=msg, rate_limited=rate, retry_after=retry)


class SchedulerTests(unittest.TestCase):
    def test_success_schedules_next_interval(self):
        s = core.SpeedScheduler(interval=300, retry_min=60, now=0)
        s.record(ok(), now=10)
        self.assertEqual(s.next_run, 310)
        self.assertTrue(s.can_run(11))

    def test_failures_back_off_and_cap_at_interval(self):
        s = core.SpeedScheduler(interval=300, retry_min=60, now=0)
        delays = []
        for _ in range(5):
            s.record(fail(), now=0)
            delays.append(s.next_run)
        self.assertEqual(delays, [60, 120, 240, 300, 300])
        s.record(ok(), now=0)
        self.assertEqual(s.failures, 0)

    def test_rate_limit_really_pauses(self):
        s = core.SpeedScheduler(interval=300, now=0)
        s.record(fail(rate=True, retry=1800), now=100)
        self.assertEqual(s.next_run, 1900)
        self.assertFalse(s.can_run(1000))   # manual clicks are blocked too
        self.assertTrue(s.can_run(1900))


class SpeedLoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(core, "HERE", self.tmp.name)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_every_attempt_updates_graph_data_and_only_successes_hit_csv(self):
        state = core.State()
        results = iter([fail(), ok(d=91.5)])
        phases = []

        def run(on_phase):
            on_phase("download")
            phases.append(state.speed_phase)
            return next(results)

        threading.Thread(target=core.speed_loop, args=(state, run), daemon=True).start()
        deadline = time.time() + 5
        while state.speed_version < 2 and time.time() < deadline:   # 1 = history loaded
            time.sleep(0.02)
        self.assertEqual(len(state.speeds), 1)
        self.assertFalse(state.speeds[-1].ok)                       # failure is plotted
        self.assertIn("403", state.speed_error)
        self.assertFalse(state.speed_running)
        self.assertTrue(state.request_speed_test())                 # manual retry allowed
        while state.speed_version < 3 and time.time() < deadline:
            time.sleep(0.02)
        self.assertTrue(state.speeds[-1].ok)
        self.assertEqual(state.speed_error, "")
        self.assertEqual(phases, ["download", "download"])
        with open(os.path.join(self.tmp.name, core.SPEED_FILE)) as f:
            lines = f.read().strip().splitlines()
        self.assertEqual(len(lines), 2)                            # header + one success
        self.assertIn("91.50", lines[1])

    def test_request_blocked_while_running_or_cooling_down(self):
        state = core.State()
        state.speed_running = True
        self.assertFalse(state.request_speed_test())
        state.speed_running = False
        state.cooldown_until = time.time() + 60
        self.assertFalse(state.request_speed_test())

    def test_history_loads_last_successes_and_skips_bad_rows(self):
        with open(os.path.join(self.tmp.name, core.SPEED_FILE), "w") as f:
            f.write("timestamp,download_mbps,upload_mbps\n")
            f.write("2026-12-09T14:40:00,85.70,9.10\n")
            f.write("garbage,row\n")
            f.write("2026-12-09T14:45:00,88.00,9.30\n")
        hist = core.load_speed_history(limit=5)
        self.assertEqual([r.download for r in hist], [85.7, 88.0])
        self.assertTrue(all(r.ok for r in hist))


class ScanTests(unittest.TestCase):
    NMAP = ("# Nmap 7.94 scan initiated\n"
            "Host: 192.168.1.1 (router.lan)\tStatus: Up\n"
            "Host: 192.168.1.235 ()\tStatus: Up\n"
            "Host: 192.168.1.9 ()\tStatus: Down\n"
            "# Nmap done\n")

    def test_parse_nmap(self):
        self.assertEqual(core.parse_nmap(self.NMAP), {"192.168.1.1": "router.lan", "192.168.1.235": ""})

    def test_parse_ping(self):
        self.assertEqual(core.parse_ping_ms("64 bytes from 8.8.8.8: icmp_seq=1 ttl=117 time=12.3 ms"), 12.3)
        self.assertEqual(core.parse_ping_ms("time<1ms"), 1.0)

    def test_device_drops_only_after_several_misses_then_returns(self):
        st = core.State()
        t0 = datetime(2026, 12, 9, 14, 0)
        ev = core.apply_scan(st, {"192.168.1.5": "phone"}, {}, t0)
        self.assertEqual(ev, [("192.168.1.5", "phone", "FIRST SEEN")])
        for i in range(core.MISSES_BEFORE_OFFLINE - 1):
            self.assertEqual(core.apply_scan(st, {}, {}, t0 + timedelta(seconds=i + 1)), [])
            self.assertTrue(st.devices["192.168.1.5"]["online"])
        ev = core.apply_scan(st, {}, {}, t0 + timedelta(seconds=10))
        self.assertEqual(ev[0][2], "DROPPED")
        self.assertFalse(st.devices["192.168.1.5"]["online"])
        ev = core.apply_scan(st, {"192.168.1.5": "phone"}, {"192.168.1.5": "Will's iPhone"},
                             t0 + timedelta(seconds=20))
        self.assertEqual(ev, [("192.168.1.5", "Will's iPhone", "BACK ONLINE")])
        self.assertIsNone(st.devices["192.168.1.5"]["dropped_at"])

    def test_missing_ping_is_reported_not_treated_as_offline(self):
        st = core.State()
        with mock.patch.object(core.shutil, "which", return_value=None):
            core.pinger_loop(st)                 # returns immediately
        self.assertIn("ping not installed", st.ping_error)
        self.assertEqual(len(st.pings), 0)

    def test_new_device_after_first_scan_is_joined(self):
        st = core.State()
        core.apply_scan(st, {"192.168.1.1": ""}, {}, datetime.now())
        ev = core.apply_scan(st, {"192.168.1.1": "", "192.168.1.7": ""}, {}, datetime.now())
        self.assertEqual(ev, [("192.168.1.7", "unknown", "JOINED")])


class ChartTests(unittest.TestCase):
    def test_nice_ceiling(self):
        self.assertEqual(charts.nice_ceiling(87), 100)
        self.assertEqual(charts.nice_ceiling(9.1), 10)
        self.assertEqual(charts.nice_ceiling(0), 4)
        self.assertEqual(charts.nice_ceiling(None), 4)
        self.assertGreaterEqual(charts.nice_ceiling(2073), 2073)

    def test_label_stride_and_change(self):
        self.assertEqual(charts.label_stride(12, 700, 70), 2)
        self.assertEqual(charts.label_stride(1, 700), 1)
        self.assertAlmostEqual(charts.pct_change(80, 88), 10.0)
        self.assertIsNone(charts.pct_change(0, 5))

    def test_plot_clamps_values(self):
        p = charts.Plot(500, 300, pad=(50, 10, 10, 30), slots=10, top=100)
        self.assertEqual(p.y(150), p.y(100))
        self.assertEqual(p.y(-5), p.baseline)


if __name__ == "__main__":
    unittest.main()
