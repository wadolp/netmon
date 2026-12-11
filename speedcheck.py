"""
speedcheck.py - quick, dependency-free internet speed test (Cloudflare endpoints).

How it works
------------
SPEED_STREAMS parallel connections download (then upload) as fast as they can
for SPEED_TEST_SECONDS each. Only bytes moved *inside* that time window are
counted, so a slow or stuck connection at the end can't drag the result down.

Each stream makes a single request per phase (one big GET, one streamed POST),
which keeps us far below Cloudflare's rate limits. The old version opened a new
POST for every 1 MB uploaded, which is what triggered the HTTP 429s.

Errors are raised as SpeedTestError subclasses with a human-readable message,
so the GUI can show *why* a test failed and back off properly.
"""

import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Optional

DOWN_URL = "https://speed.cloudflare.com/__down?bytes={bytes}"
UP_URL = "https://speed.cloudflare.com/__up"
# Cloudflare rejects __down requests of 100,000,000 bytes or more with HTTP 403.
MAX_DOWN_BYTES = 99_000_000
DOWN_BYTES = 50_000_000          # per request; a stream re-requests if it finishes early
CHUNK = 64 * 1024
USER_AGENT = "Mozilla/5.0 (netmon home network monitor)"

DEFAULT_SECONDS = 4.0
DEFAULT_STREAMS = 2
CONNECT_TIMEOUT = 10             # seconds to wait for a socket read/connect
RATE_LIMIT_BACKOFF = 30 * 60     # used when a 429 has no Retry-After header


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------
class SpeedTestError(Exception):
    """A speed test failed. str(e) is a short message suitable for the UI."""


class RateLimitedError(SpeedTestError):
    def __init__(self, retry_after: float):
        self.retry_after = max(60.0, float(retry_after))
        super().__init__(f"rate limited by Cloudflare (HTTP 429), retrying in "
                         f"{format_duration(self.retry_after)}")


def format_duration(seconds: float) -> str:
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h {seconds % 3600 // 60}m"


def _retry_after(err: urllib.error.HTTPError) -> float:
    value = err.headers.get("Retry-After") if err.headers else None
    try:
        return float(value)
    except (TypeError, ValueError):
        return RATE_LIMIT_BACKOFF


def classify_error(err: BaseException, phase: str) -> SpeedTestError:
    """Turn any low-level exception into a SpeedTestError with a clear message."""
    if isinstance(err, SpeedTestError):
        return err
    if isinstance(err, urllib.error.HTTPError):
        if err.code == 429:
            return RateLimitedError(_retry_after(err))
        return SpeedTestError(f"{phase} failed: server returned HTTP {err.code} {err.reason}")
    if isinstance(err, urllib.error.URLError):
        reason = err.reason
        if isinstance(reason, TimeoutError) or "timed out" in str(reason):
            return SpeedTestError(f"{phase} failed: connection timed out")
        return SpeedTestError(f"{phase} failed: cannot reach speed.cloudflare.com ({reason})")
    if isinstance(err, (TimeoutError, OSError)) and "timed out" in str(err):
        return SpeedTestError(f"{phase} failed: connection timed out")
    if isinstance(err, OSError):
        return SpeedTestError(f"{phase} failed: network error ({err})")
    return SpeedTestError(f"{phase} failed: {err.__class__.__name__}: {err}")


# --------------------------------------------------------------------------
# Result
# --------------------------------------------------------------------------
@dataclass
class SpeedResult:
    timestamp: datetime
    download: Optional[float] = None    # Mbps
    upload: Optional[float] = None      # Mbps
    error: str = ""
    rate_limited: bool = False
    retry_after: float = 0.0
    extra: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.error and self.download is not None and self.upload is not None


# --------------------------------------------------------------------------
# Measurement
# --------------------------------------------------------------------------
class _Window:
    """Thread-safe byte counter that ignores anything after the deadline."""

    def __init__(self, seconds: float, clock: Callable[[], float]):
        self.clock = clock
        self.start = clock()
        self.deadline = self.start + seconds
        self.bytes = 0
        self.errors = []
        self._lock = threading.Lock()

    def open(self) -> bool:
        return self.clock() < self.deadline

    def add(self, n: int) -> None:
        if self.clock() <= self.deadline:
            with self._lock:
                self.bytes += n

    def mbps(self) -> float:
        elapsed = min(self.clock(), self.deadline) - self.start
        if elapsed <= 0:
            return 0.0
        return self.bytes * 8 / elapsed / 1_000_000


def _download_stream(win: _Window, urlopen, down_bytes: int) -> None:
    url = DOWN_URL.format(bytes=min(down_bytes, MAX_DOWN_BYTES))
    while win.open():
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urlopen(req, timeout=CONNECT_TIMEOUT) as resp:
            while win.open():
                chunk = resp.read(CHUNK)
                if not chunk:
                    break               # finished this file early: request another
                win.add(len(chunk))


def _upload_stream(win: _Window, urlopen, _down_bytes: int) -> None:
    block = os.urandom(CHUNK)

    def body():
        # Each yield happens after the previous chunk was handed to the socket,
        # so counting here tracks real progress without one POST per megabyte.
        while win.open():
            yield block
            win.add(len(block))

    req = urllib.request.Request(UP_URL, data=body(), method="POST",
                                 headers={"User-Agent": USER_AGENT,
                                          "Content-Type": "application/octet-stream"})
    with urlopen(req, timeout=CONNECT_TIMEOUT) as resp:
        resp.read()                     # make sure the server accepted the upload


def measure(phase: str, worker, seconds: float, streams: int, urlopen,
            down_bytes: int = DOWN_BYTES, clock: Callable[[], float] = time.monotonic) -> float:
    """Run `streams` copies of `worker` in parallel and return Mbps.

    Any stream failing fails the whole phase: a silently dead stream would
    otherwise report roughly half the real speed and draw a fake dip.
    """
    win = _Window(seconds, clock)

    def run():
        try:
            worker(win, urlopen, down_bytes)
        except BaseException as e:      # noqa: BLE001 - reported below
            win.errors.append(e)

    threads = [threading.Thread(target=run, daemon=True, name=f"speed-{phase}-{i}")
               for i in range(streams)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=seconds + CONNECT_TIMEOUT + 5)

    if win.errors:
        errs = [classify_error(e, phase) for e in win.errors]
        # A rate limit is the most actionable error, report it first.
        raise next((e for e in errs if isinstance(e, RateLimitedError)), errs[0])
    if any(t.is_alive() for t in threads):
        raise SpeedTestError(f"{phase} failed: connection stalled")
    if win.bytes == 0:
        raise SpeedTestError(f"{phase} failed: no data transferred")
    return win.mbps()


def run_speedtest(seconds: float = DEFAULT_SECONDS, streams: int = DEFAULT_STREAMS,
                  urlopen=urllib.request.urlopen,
                  on_phase: Optional[Callable[[str], None]] = None,
                  now: Callable[[], datetime] = datetime.now) -> SpeedResult:
    """Run download + upload. Never raises; failures come back in SpeedResult.error."""
    try:
        if on_phase:
            on_phase("download")
        down = measure("download", _download_stream, seconds, streams, urlopen)
        if on_phase:
            on_phase("upload")
        up = measure("upload", _upload_stream, seconds, streams, urlopen)
        return SpeedResult(now(), down, up)
    except RateLimitedError as e:
        return SpeedResult(now(), error=str(e), rate_limited=True, retry_after=e.retry_after)
    except SpeedTestError as e:
        return SpeedResult(now(), error=str(e))
    except Exception as e:              # noqa: BLE001 - never kill the caller's thread
        return SpeedResult(now(), error=str(classify_error(e, "speed test")))


if __name__ == "__main__":
    r = run_speedtest(on_phase=lambda p: print(f"testing {p}..."))
    print(f"down {r.download:.1f} Mbps  up {r.upload:.1f} Mbps" if r.ok else f"FAILED: {r.error}")
