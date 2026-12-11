"""
netmon_core.py - background monitoring for netmon_gui.py (no GUI code here).

Three daemon threads write into one shared State object:
  scanner_loop  - `nmap -sn` on the local subnet every SCAN_EVERY seconds
  pinger_loop   - pings Google DNS every PING_EVERY seconds
  speed_loop    - runs speedcheck.run_speedtest() on a schedule or on demand
"""

import csv
import ipaddress
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from datetime import datetime

import speedcheck

# ---- settings you can change -------------------------------------------
SCAN_EVERY = 5               # seconds between nmap scans
PING_EVERY = 5               # seconds between pings to Google DNS
SPEED_EVERY = 300            # seconds between automatic speed tests (5 min)
SPEED_TEST_SECONDS = 4       # how long each half (download / upload) runs
SPEED_STREAMS = 2            # parallel connections (more = more accurate on fast lines)
SPEED_RETRY_MIN = 60         # first retry after a failed test; doubles up to SPEED_EVERY
MISSES_BEFORE_OFFLINE = 3    # scans a device must miss before it counts as dropped
MAX_SPEED_POINTS = 12        # tests shown on the speed graph
MAX_PING_POINTS = 60         # pings shown on the latency graph (60 x 5s = 5 min)
SUBNET = None                # e.g. "192.168.1.0/24"; None = detect automatically
GOOGLE_DNS = "8.8.8.8"
NAMES_FILE = "names.txt"
EVENTS_FILE = "events.csv"
SPEED_FILE = "speedtests.csv"
# -------------------------------------------------------------------------

HERE = os.path.dirname(os.path.abspath(__file__))


def path(name):
    return os.path.join(HERE, name)


def append_csv(file, header, row):
    new = not os.path.exists(path(file))
    with open(path(file), "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(header)
        w.writerow(row)


# ==========================================================================
# Shared state - background threads write it, the GUI reads a snapshot.
# ==========================================================================
class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.devices = {}          # ip -> dict(name, host, first_seen, last_seen, misses, online, dropped_at)
        self.subnet = "?"
        self.last_scan = None
        self.scan_error = ""
        self.ping_error = ""                            # e.g. ping binary missing
        self.pings = deque(maxlen=MAX_PING_POINTS)      # (time, ms or None)
        self.speeds = deque(maxlen=MAX_SPEED_POINTS)    # speedcheck.SpeedResult (incl. failures)
        self.speed_status = "waiting for first test"
        self.speed_error = ""
        self.speed_phase = ""                           # "", "download", "upload"
        self.speed_running = False
        self.cooldown_until = 0.0                       # time.time() before which tests are blocked
        self.next_speed_at = 0.0
        self.speed_now = threading.Event()              # set by the "Run test" button
        self.speed_version = 0                          # bumps on every finished test

    def request_speed_test(self):
        """Called from the GUI. Returns False if a test can't start right now."""
        with self.lock:
            if self.speed_running or time.time() < self.cooldown_until:
                return False
        self.speed_now.set()
        return True


STATE = State()


# ==========================================================================
# 1. Device scanning with nmap
# ==========================================================================
def detect_subnet():
    """Find the subnet of the interface your default route uses, e.g. 192.168.1.0/24."""
    if SUBNET:
        return SUBNET
    route = subprocess.run(["ip", "route", "show", "default"],
                           capture_output=True, text=True, timeout=5).stdout
    dev = re.search(r"\bdev (\S+)", route)
    if not dev:
        raise RuntimeError("no default route - are you connected to a network?")
    addr = subprocess.run(["ip", "-o", "-f", "inet", "addr", "show", "dev", dev.group(1)],
                          capture_output=True, text=True, timeout=5).stdout
    cidr = re.search(r"inet (\S+)", addr)
    if not cidr:
        raise RuntimeError(f"no IPv4 address on {dev.group(1)}")
    return str(ipaddress.ip_interface(cidr.group(1)).network)


def parse_nmap(out):
    """Parse `nmap -oG -` output into {ip: hostname} for hosts that are up."""
    found = {}
    # Greppable output lines look like:  Host: 192.168.1.1 (router.lan)	Status: Up
    for ip, name in re.findall(r"^Host: (\S+) \((.*?)\)\s+Status: Up", out, re.M):
        found[ip] = name
    return found


def nmap_scan(subnet):
    r = subprocess.run(["nmap", "-sn", "-oG", "-", subnet],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or "nmap exited with an error").strip().splitlines()[-1])
    return parse_nmap(r.stdout)


def load_names():
    names = {}
    if os.path.exists(path(NAMES_FILE)):
        with open(path(NAMES_FILE)) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "," in line:
                    ip, name = [p.strip() for p in line.split(",", 1)]
                    names[ip] = name
    return names


def log_event(ip, name, event):
    try:
        append_csv(EVENTS_FILE, ["timestamp", "ip", "name", "event"],
                   [datetime.now().isoformat(timespec="seconds"), ip, name, event])
    except OSError:
        pass                                   # a full disk shouldn't kill the scanner


def apply_scan(state, found, names, ts):
    """Merge one scan result into state.devices. Returns the events to log."""
    events = []
    first_scan = state.last_scan is None
    for ip, host in found.items():
        name = names.get(ip) or host or "unknown"
        d = state.devices.get(ip)
        if d is None:
            state.devices[ip] = dict(name=name, host=host, first_seen=ts, last_seen=ts,
                                     misses=0, online=True, dropped_at=None)
            events.append((ip, name, "FIRST SEEN" if first_scan else "JOINED"))
        else:
            if not d["online"]:
                events.append((ip, name, "BACK ONLINE"))
            d.update(name=name, host=host or d.get("host", ""), last_seen=ts,
                     misses=0, online=True, dropped_at=None)
    # Devices that did NOT answer - only drop them after several misses
    # (phones sleep their Wi-Fi and skip scans; this stops false alarms)
    for ip, d in state.devices.items():
        if ip in found:
            continue
        d["name"] = names.get(ip) or d.get("host") or d["name"]
        if d["online"]:
            d["misses"] += 1
            if d["misses"] >= MISSES_BEFORE_OFFLINE:
                d["online"] = False
                d["dropped_at"] = ts
                events.append((ip, d["name"], "DROPPED"))
    state.last_scan = ts
    state.scan_error = ""
    return events


def scanner_loop(state=STATE):
    # Keep retrying: on a Pi the network is often not up yet when we start.
    while True:
        try:
            subnet = detect_subnet()
            break
        except Exception as e:
            with state.lock:
                state.scan_error = f"subnet: {e}"
            time.sleep(SCAN_EVERY)
    with state.lock:
        state.subnet = subnet
        state.scan_error = ""

    while True:
        started = time.time()
        try:
            found, error = nmap_scan(subnet), ""
        except FileNotFoundError:
            found, error = None, "nmap not installed: sudo apt install nmap"
        except subprocess.TimeoutExpired:
            found, error = None, "scan timed out"
        except Exception as e:
            found, error = None, f"scan failed: {e}"

        if found is not None:
            names = load_names()
            with state.lock:
                events = apply_scan(state, found, names, datetime.now())
            for ev in events:                  # file I/O outside the lock
                log_event(*ev)
        else:
            with state.lock:
                state.scan_error = error

        time.sleep(max(0.5, SCAN_EVERY - (time.time() - started)))


# ==========================================================================
# 2. Ping Google DNS
# ==========================================================================
def parse_ping_ms(output):
    m = re.search(r"time[=<]\s*([\d.]+)", output)
    return float(m.group(1)) if m else 0.0


def ping(ip, timeout=2):
    """Ping once. Return latency in ms, or None if no reply."""
    try:
        r = subprocess.run(["ping", "-c", "1", "-W", str(timeout), ip],
                           capture_output=True, text=True, timeout=timeout + 3)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return parse_ping_ms(r.stdout)


def pinger_loop(state=STATE):
    if not shutil.which("ping"):
        # Don't report "internet offline" when the real problem is a missing tool.
        with state.lock:
            state.ping_error = "ping not installed: sudo apt install iputils-ping"
        return
    while True:
        started = time.time()
        ms = ping(GOOGLE_DNS)
        with state.lock:
            state.pings.append((datetime.now(), ms))
        time.sleep(max(0.5, PING_EVERY - (time.time() - started)))


# ==========================================================================
# 3. Speed tests
# ==========================================================================
class SpeedScheduler:
    """Decides when the next automatic test runs, with backoff after failures."""

    def __init__(self, interval=SPEED_EVERY, retry_min=SPEED_RETRY_MIN, first_delay=2.0, now=None):
        now = time.time() if now is None else now
        self.interval = interval
        self.retry_min = retry_min
        self.failures = 0
        self.next_run = now + first_delay
        self.cooldown_until = 0.0

    def seconds_until_due(self, now):
        return max(0.0, self.next_run - now)

    def can_run(self, now):
        return now >= self.cooldown_until

    def record(self, result, now):
        if result.ok:
            self.failures = 0
            self.cooldown_until = 0.0
            self.next_run = now + self.interval
        elif result.rate_limited:
            self.failures += 1
            self.cooldown_until = now + result.retry_after
            self.next_run = self.cooldown_until
        else:
            self.failures += 1
            delay = min(self.interval, self.retry_min * 2 ** (self.failures - 1))
            self.next_run = now + delay


def load_speed_history(limit=MAX_SPEED_POINTS):
    """Read the last few successful tests from speedtests.csv so the graph
    isn't empty after a restart."""
    results = []
    try:
        with open(path(SPEED_FILE), newline="") as f:
            for row in csv.DictReader(f):
                try:
                    results.append(speedcheck.SpeedResult(
                        datetime.fromisoformat(row["timestamp"]),
                        float(row["download_mbps"]), float(row["upload_mbps"])))
                except (KeyError, TypeError, ValueError):
                    continue
    except OSError:
        return []
    return results[-limit:]


def speed_loop(state=STATE, run=None):
    run = run or (lambda on_phase: speedcheck.run_speedtest(
        SPEED_TEST_SECONDS, SPEED_STREAMS, on_phase=on_phase))
    sched = SpeedScheduler()
    with state.lock:
        state.speeds.extend(load_speed_history())
        state.next_speed_at = sched.next_run
        state.speed_version += 1
    while True:
        state.speed_now.wait(timeout=sched.seconds_until_due(time.time()))
        state.speed_now.clear()
        if not sched.can_run(time.time()):
            continue                            # still cooling down after a 429

        def on_phase(phase):
            with state.lock:
                state.speed_phase = phase
                state.speed_status = f"testing {phase}"

        with state.lock:
            state.speed_running = True
            state.speed_error = ""
            state.speed_status = "starting test"
        result = run(on_phase)
        now = time.time()
        sched.record(result, now)
        with state.lock:
            state.speeds.append(result)         # failures too, so the graph always updates
            state.speed_running = False
            state.speed_phase = ""
            state.cooldown_until = sched.cooldown_until
            state.next_speed_at = sched.next_run
            state.speed_error = result.error
            state.speed_status = (f"last test {result.timestamp:%H:%M:%S}" if result.ok
                                  else result.error)
            state.speed_version += 1
        state.speed_now.clear()                 # ignore clicks that arrived mid-test
        if result.ok:
            try:
                append_csv(SPEED_FILE, ["timestamp", "download_mbps", "upload_mbps"],
                           [result.timestamp.isoformat(timespec="seconds"),
                            f"{result.download:.2f}", f"{result.upload:.2f}"])
            except OSError:
                pass


def start_background_threads(state=STATE):
    for target in (scanner_loop, pinger_loop, speed_loop):
        threading.Thread(target=target, args=(state,), daemon=True, name=target.__name__).start()
