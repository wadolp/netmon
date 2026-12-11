import io
import threading
import time
import unittest
import urllib.error
from email.message import Message
from urllib.parse import parse_qs, urlparse

import speedcheck


class FakeResp:
    def __init__(self, total=10**9, chunk_delay=0.001):
        self.left, self.delay = total, chunk_delay

    def read(self, n=-1):
        time.sleep(self.delay)
        if self.left <= 0:
            return b""
        k = self.left if n < 0 else min(n, self.left)
        self.left -= k
        return b"\0" * k

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def http_error(code, retry_after=None):
    hdrs = Message()
    if retry_after is not None:
        hdrs["Retry-After"] = str(retry_after)
    return urllib.error.HTTPError("https://speed.cloudflare.com", code, "err", hdrs, io.BytesIO())


class FakeOpener:
    """Records requests; `fail` maps 'GET'/'POST' to an exception (or a callable)."""

    def __init__(self, fail=None):
        self.fail = fail or {}
        self.calls = []
        self.lock = threading.Lock()

    def __call__(self, req, timeout=None):
        method = req.get_method()
        with self.lock:
            self.calls.append((method, req.full_url))
            n = len(self.calls)
        err = self.fail.get(method)
        if callable(err) and not isinstance(err, BaseException):
            err = err(n)
        if err:
            raise err
        if method == "POST":
            for _ in req.data:          # drain the streamed body like a socket would
                time.sleep(0.001)
            return FakeResp(total=0)
        return FakeResp()


class SpeedcheckTests(unittest.TestCase):
    def test_download_size_is_below_cloudflare_cap(self):
        # Cloudflare answers HTTP 403 for bytes >= 100,000,000 (the master bug).
        opener = FakeOpener()
        speedcheck.measure("download", speedcheck._download_stream, 0.2, 2, opener)
        for _, url in opener.calls:
            self.assertLess(int(parse_qs(urlparse(url).query)["bytes"][0]), 100_000_000)
        self.assertLess(speedcheck.MAX_DOWN_BYTES, 100_000_000)

    def test_successful_run_reports_both_speeds(self):
        r = speedcheck.run_speedtest(seconds=0.3, streams=2, urlopen=FakeOpener())
        self.assertTrue(r.ok, r.error)
        self.assertGreater(r.download, 0)
        self.assertGreater(r.upload, 0)

    def test_upload_uses_one_request_per_stream(self):
        # The old code POSTed every 1 MB, which got us rate limited (HTTP 429).
        opener = FakeOpener()
        speedcheck.measure("upload", speedcheck._upload_stream, 0.3, 3, opener)
        self.assertEqual(sum(1 for m, _ in opener.calls if m == "POST"), 3)

    def test_rate_limit_is_reported_with_retry_after(self):
        r = speedcheck.run_speedtest(0.2, 2, urlopen=FakeOpener({"GET": http_error(429, 900)}))
        self.assertFalse(r.ok)
        self.assertTrue(r.rate_limited)
        self.assertEqual(r.retry_after, 900)
        self.assertIn("429", r.error)

    def test_rate_limit_without_header_uses_default_backoff(self):
        r = speedcheck.run_speedtest(0.2, 1, urlopen=FakeOpener({"POST": http_error(429)}))
        self.assertTrue(r.rate_limited)
        self.assertEqual(r.retry_after, speedcheck.RATE_LIMIT_BACKOFF)

    def test_http_403_becomes_clear_error_not_exception(self):
        r = speedcheck.run_speedtest(0.2, 2, urlopen=FakeOpener({"GET": http_error(403)}))
        self.assertFalse(r.ok)
        self.assertFalse(r.rate_limited)
        self.assertIn("HTTP 403", r.error)
        self.assertIsNotNone(r.timestamp)

    def test_one_failed_stream_fails_the_test_instead_of_halving_speed(self):
        opener = FakeOpener({"GET": lambda n: http_error(503) if n == 2 else None})
        r = speedcheck.run_speedtest(0.3, 2, urlopen=opener)
        self.assertFalse(r.ok)
        self.assertIn("503", r.error)

    def test_unreachable_network(self):
        r = speedcheck.run_speedtest(0.2, 1, urlopen=FakeOpener(
            {"GET": urllib.error.URLError("Name or service not known")}))
        self.assertIn("cannot reach", r.error)

    def test_timeout_message(self):
        r = speedcheck.run_speedtest(0.2, 1, urlopen=FakeOpener({"GET": TimeoutError("timed out")}))
        self.assertIn("timed out", r.error)

    def test_bytes_after_deadline_are_ignored(self):
        t = [100.0]
        win = speedcheck._Window(2.0, clock=lambda: t[0])
        win.add(1_000_000)
        t[0] = 101.0
        win.add(1_000_000)
        t[0] = 110.0                     # a straggler finishes long after the window
        win.add(50_000_000)
        self.assertEqual(win.bytes, 2_000_000)
        self.assertAlmostEqual(win.mbps(), 2_000_000 * 8 / 2.0 / 1e6)

    def test_format_duration(self):
        self.assertEqual(speedcheck.format_duration(42), "42s")
        self.assertEqual(speedcheck.format_duration(1800), "30m")
        self.assertEqual(speedcheck.format_duration(3900), "1h 5m")


if __name__ == "__main__":
    unittest.main()
