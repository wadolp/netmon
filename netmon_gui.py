#!/usr/bin/env python3
"""
netmon_gui.py - home network monitor with a GUI (Ubuntu / Raspberry Pi OS)

What it does (each job runs in its own background thread):
  1. DEVICE SCAN   - runs `nmap -sn` on your local subnet every SCAN_EVERY seconds
                     and builds the device list automatically (no devices.txt needed).
  2. GOOGLE PING   - pings Google DNS (8.8.8.8) every PING_EVERY seconds.
  3. SPEED TEST    - quick ~6 second download + upload test every SPEED_EVERY seconds
                     (or when you click "Run speed test now").
The window shows:
  - a stock-ticker style graph of the last 10 speed tests
  - a latency graph to Google DNS
  - devices online right now
  - recently dropped devices (seen before, offline now)
Every join / drop is logged to events.csv. Speed tests go to speedtests.csv.

Setup (one time):
    sudo apt install nmap python3-tk
Run:
    python3 netmon_gui.py
Optional: create names.txt with lines like  192.168.1.233,my_iphone  to give
devices friendly names. It's re-read on every scan, so edits show up live.
"""

import csv
import ipaddress
import os
import re
import subprocess
import threading
import time
import tkinter as tk
import urllib.request
from collections import deque
from datetime import datetime
from tkinter import ttk

# ---- settings you can change -------------------------------------------
SCAN_EVERY = 5               # seconds between nmap scans
PING_EVERY = 5               # seconds between pings to Google DNS
SPEED_EVERY = 300            # seconds between automatic speed tests (5 min)
SPEED_TEST_SECONDS = 3       # how long each half (download / upload) runs
SPEED_STREAMS = 2            # parallel connections (more = more accurate on fast lines)
MISSES_BEFORE_OFFLINE = 3    # scans a device must miss before it counts as dropped
MAX_SPEED_POINTS = 10        # tests shown on the speed graph
MAX_PING_POINTS = 60         # pings shown on the latency graph (60 x 5s = 5 min)
SUBNET = None                # e.g. "192.168.1.0/24"; None = detect automatically
GOOGLE_DNS = "8.8.8.8"
NAMES_FILE = "names.txt"
EVENTS_FILE = "events.csv"
SPEED_FILE = "speedtests.csv"
# Cloudflare's public speed-test endpoints (the same ones speed.cloudflare.com uses)
DOWN_URL = "https://speed.cloudflare.com/__down?bytes=100000000"
UP_URL = "https://speed.cloudflare.com/__up"
# -------------------------------------------------------------------------

HERE = os.path.dirname(os.path.abspath(__file__))
UA = {"User-Agent": "Mozilla/5.0 (netmon_gui home monitor)"}


def path(name):
    return os.path.join(HERE, name)


def now_str():
    return datetime.now().strftime("%H:%M:%S")


def append_csv(file, header, row):
    new = not os.path.exists(path(file))
    with open(path(file), "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(header)
        w.writerow(row)


# ==========================================================================
# Shared state - background threads write it, the GUI reads it.
# The lock stops two threads from changing it at the same moment.
# ==========================================================================
class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.devices = {}          # ip -> dict(name, first_seen, last_seen, misses, online, dropped_at)
        self.subnet = "?"
        self.last_scan = None
        self.scan_error = ""
        self.pings = deque(maxlen=MAX_PING_POINTS)      # (time, ms or None)
        self.speeds = deque(maxlen=MAX_SPEED_POINTS)    # (time, down_mbps, up_mbps)
        self.speed_status = "waiting for first test..."
        self.speed_running = False
        self.speed_now = threading.Event()              # set by the button


STATE = State()


# ==========================================================================
# 1. Device scanning with nmap
# ==========================================================================
def detect_subnet():
    """Find the subnet of the interface your default route uses, e.g. 192.168.1.0/24."""
    if SUBNET:
        return SUBNET
    route = subprocess.run(["ip", "route", "show", "default"], capture_output=True, text=True).stdout
    dev = re.search(r"\bdev (\S+)", route)
    if not dev:
        raise RuntimeError("No default route - are you connected to a network?")
    addr = subprocess.run(["ip", "-o", "-f", "inet", "addr", "show", "dev", dev.group(1)],
                          capture_output=True, text=True).stdout
    cidr = re.search(r"inet (\S+)", addr)
    if not cidr:
        raise RuntimeError(f"No IPv4 address on {dev.group(1)}")
    return str(ipaddress.ip_interface(cidr.group(1)).network)


def nmap_scan(subnet):
    """Return {ip: hostname} for every host that answered."""
    out = subprocess.run(["nmap", "-sn", "-oG", "-", subnet],
                         capture_output=True, text=True, timeout=60).stdout
    found = {}
    # Greppable output lines look like:  Host: 192.168.1.1 (router.lan)	Status: Up
    for ip, name in re.findall(r"Host: (\S+) \((.*?)\)\s+Status: Up", out):
        found[ip] = name
    return found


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
    append_csv(EVENTS_FILE, ["timestamp", "ip", "name", "event"],
               [datetime.now().isoformat(timespec="seconds"), ip, name, event])


def scanner_loop():
    try:
        subnet = detect_subnet()
    except Exception as e:
        with STATE.lock:
            STATE.scan_error = str(e)
        return
    with STATE.lock:
        STATE.subnet = subnet

    while True:
        started = time.time()
        try:
            found = nmap_scan(subnet)
            error = ""
        except FileNotFoundError:
            found, error = None, "nmap not installed: sudo apt install nmap"
        except Exception as e:
            found, error = None, f"scan failed: {e}"

        if found is not None:
            names = load_names()
            ts = datetime.now()
            with STATE.lock:
                first_scan = STATE.last_scan is None
                # Devices that answered this scan
                for ip, host in found.items():
                    name = names.get(ip) or host or "unknown"
                    d = STATE.devices.get(ip)
                    if d is None:
                        STATE.devices[ip] = dict(name=name, first_seen=ts, last_seen=ts,
                                                 misses=0, online=True, dropped_at=None)
                        log_event(ip, name, "FIRST SEEN" if first_scan else "JOINED")
                    else:
                        if not d["online"]:
                            log_event(ip, name, "BACK ONLINE")
                        d.update(name=name, last_seen=ts, misses=0, online=True, dropped_at=None)
                # Devices that did NOT answer - only drop them after several misses
                # (phones sleep their Wi-Fi and skip scans; this stops false alarms)
                for ip, d in STATE.devices.items():
                    if ip in found:
                        continue
                    d["name"] = names.get(ip, d["name"])
                    if d["online"]:
                        d["misses"] += 1
                        if d["misses"] >= MISSES_BEFORE_OFFLINE:
                            d["online"] = False
                            d["dropped_at"] = ts
                            log_event(ip, d["name"], "DROPPED")
                STATE.last_scan = ts
                STATE.scan_error = ""
        else:
            with STATE.lock:
                STATE.scan_error = error

        time.sleep(max(0.5, SCAN_EVERY - (time.time() - started)))


# ==========================================================================
# 2. Ping Google DNS
# ==========================================================================
def ping(ip, timeout=2):
    """Ping once. Return latency in ms, or None if no reply."""
    try:
        r = subprocess.run(["ping", "-c", "1", "-W", str(timeout), ip],
                           capture_output=True, text=True)
    except FileNotFoundError:
        return None
    if r.returncode != 0:
        return None
    m = re.search(r"time[=<]\s*([\d.]+)", r.stdout)
    return float(m.group(1)) if m else 0.0


def pinger_loop():
    while True:
        started = time.time()
        ms = ping(GOOGLE_DNS)
        with STATE.lock:
            STATE.pings.append((datetime.now(), ms))
        time.sleep(max(0.5, PING_EVERY - (time.time() - started)))


# ==========================================================================
# 3. Quick speed test
#    Several connections download (then upload) as fast as they can for a few
#    seconds. Total bits moved / seconds = Mbps.
# ==========================================================================
def _download_worker(deadline, counter, lock):
    while time.time() < deadline:
        req = urllib.request.Request(DOWN_URL, headers=UA)
        with urllib.request.urlopen(req, timeout=10) as resp:
            while time.time() < deadline:
                chunk = resp.read(65536)
                if not chunk:
                    break
                with lock:
                    counter[0] += len(chunk)


def _upload_worker(deadline, counter, lock):
    payload = os.urandom(1_000_000)          # 1 MB of random bytes per request
    while time.time() < deadline:
        req = urllib.request.Request(UP_URL, data=payload, method="POST",
                                     headers={**UA, "Content-Type": "application/octet-stream"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
        with lock:
            counter[0] += len(payload)       # only count uploads the server confirmed


def _measure(worker):
    counter, lock, errors = [0], threading.Lock(), []

    def run():
        try:
            worker(deadline, counter, lock)
        except Exception as e:
            errors.append(e)

    start = time.time()
    deadline = start + SPEED_TEST_SECONDS
    threads = [threading.Thread(target=run, daemon=True) for _ in range(SPEED_STREAMS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=SPEED_TEST_SECONDS + 20)
    elapsed = time.time() - start
    if counter[0] == 0 and errors:
        raise errors[0]
    return counter[0] * 8 / elapsed / 1_000_000      # bytes -> bits -> Mbps


def run_speedtest():
    down = _measure(_download_worker)
    up = _measure(_upload_worker)
    return down, up


def speed_loop():
    next_auto = time.time() + 2                      # first test shortly after start
    while True:
        triggered = STATE.speed_now.wait(timeout=max(0, next_auto - time.time()))
        STATE.speed_now.clear()
        with STATE.lock:
            STATE.speed_running = True
            STATE.speed_status = "testing..."
        try:
            down, up = run_speedtest()
            ts = datetime.now()
            with STATE.lock:
                STATE.speeds.append((ts, down, up))
                STATE.speed_status = f"last test {ts.strftime('%H:%M:%S')}"
            append_csv(SPEED_FILE, ["timestamp", "download_mbps", "upload_mbps"],
                       [ts.isoformat(timespec="seconds"), f"{down:.2f}", f"{up:.2f}"])
        except Exception as e:
            with STATE.lock:
                if "429" in str(e):
                    STATE.speed_status = "rate limited by CloudFlare - pausing 30 min"
                else:
                    STATE.speed_status = f"speed test failed: {e}"
        with STATE.lock:
            STATE.speed_running = False
        next_auto = time.time() + SPEED_EVERY


# ==========================================================================
# GUI
# ==========================================================================
BG, PANEL, GRID, TEXT, MUTE = "#11161c", "#1a2129", "#2a333d", "#e6e9ec", "#8b96a1"
GREEN, RED, BLUE, AMBER = "#3ecf8e", "#ef6461", "#4da3ff", "#f2b84b"


def ago(ts):
    s = int((datetime.now() - ts).total_seconds())
    if s < 60:
        return f"{s}s ago"
    if s < 3600:
        return f"{s // 60}m ago"
    return f"{s // 3600}h {s % 3600 // 60}m ago"


class App:
    def __init__(self, root):
        self.root = root
        root.title("Home Network Monitor")
        root.configure(bg=BG)
        root.geometry("1150x720")
        root.minsize(900, 600)

        style = ttk.Style()
        style.theme_use("clam")
        style.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=TEXT,
                        rowheight=24, borderwidth=0)
        style.configure("Treeview.Heading", background=GRID, foreground=TEXT, relief="flat")
        style.map("Treeview", background=[("selected", "#2d3f52")])

        # ---- top bar ----
        top = tk.Frame(root, bg=BG)
        top.pack(fill="x", padx=14, pady=(12, 6))
        self.net_label = tk.Label(top, text="Internet: ...", bg=BG, fg=TEXT, font=("Sans", 14, "bold"))
        self.net_label.pack(side="left")
        self.info_label = tk.Label(top, text="", bg=BG, fg=MUTE, font=("Sans", 10))
        self.info_label.pack(side="left", padx=16)
        self.btn = tk.Button(top, text="Run speed test now", command=STATE.speed_now.set,
                             bg=GRID, fg=TEXT, activebackground=BLUE, relief="flat", padx=10, pady=4)
        self.btn.pack(side="right")

        body = tk.Frame(root, bg=BG)
        body.pack(fill="both", expand=True, padx=14, pady=(0, 12))
        body.columnconfigure(0, weight=3)
        body.columnconfigure(1, weight=2)
        body.rowconfigure(0, weight=1)

        # ---- left: graphs ----
        left = tk.Frame(body, bg=BG)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        self.speed_title = tk.Label(left, text="Internet speed (last 10 tests)", bg=BG, fg=TEXT,
                                    font=("Sans", 11, "bold"), anchor="w")
        self.speed_title.pack(fill="x")
        self.speed_canvas = tk.Canvas(left, bg=PANEL, highlightthickness=0, height=330)
        self.speed_canvas.pack(fill="both", expand=True, pady=(4, 10))
        self.ping_title = tk.Label(left, text="Latency to Google DNS (8.8.8.8)", bg=BG, fg=TEXT,
                                   font=("Sans", 11, "bold"), anchor="w")
        self.ping_title.pack(fill="x")
        self.ping_canvas = tk.Canvas(left, bg=PANEL, highlightthickness=0, height=170)
        self.ping_canvas.pack(fill="both", expand=True, pady=(4, 0))

        # ---- right: device lists ----
        right = tk.Frame(body, bg=BG)
        right.grid(row=0, column=1, sticky="nsew")
        self.online_title = tk.Label(right, text="Online", bg=BG, fg=GREEN,
                                     font=("Sans", 11, "bold"), anchor="w")
        self.online_title.pack(fill="x")
        self.online = self._tree(right, ("name", "ip", "seen"), ("Device", "IP", "Last seen"), 12, (190, 110, 80))
        self.dropped_title = tk.Label(right, text="Recently dropped", bg=BG, fg=RED,
                                      font=("Sans", 11, "bold"), anchor="w")
        self.dropped_title.pack(fill="x", pady=(10, 0))
        self.dropped = self._tree(right, ("name", "ip", "dropped"), ("Device", "IP", "Dropped"), 7, (130, 100, 150))

        self.refresh()

    def _tree(self, parent, cols, heads, height, widths):
        t = ttk.Treeview(parent, columns=cols, show="headings", height=height)
        for c, h, w in zip(cols, heads, widths):
            t.heading(c, text=h)
            t.column(c, width=w, anchor="w")
        t.pack(fill="both", expand=True, pady=(4, 0))
        return t

    # ---- refresh every second from shared state ----
    def refresh(self):
        with STATE.lock:
            devices = {ip: dict(d) for ip, d in STATE.devices.items()}
            pings = list(STATE.pings)
            speeds = list(STATE.speeds)
            subnet, last_scan, err = STATE.subnet, STATE.last_scan, STATE.scan_error
            speed_status, running = STATE.speed_status, STATE.speed_running

        # top bar
        last_ping = pings[-1][1] if pings else "?"
        if last_ping is None:
            self.net_label.config(text="Internet: OFFLINE", fg=RED)
        elif last_ping == "?":
            self.net_label.config(text="Internet: checking...", fg=MUTE)
        else:
            self.net_label.config(text=f"Internet: ONLINE  {last_ping:.0f} ms", fg=GREEN)
        scan_txt = f"scanned {ago(last_scan)}" if last_scan else "first scan running..."
        self.info_label.config(text=f"Subnet {subnet}  |  {scan_txt}  |  speed: {speed_status}"
                               + (f"  |  {err}" if err else ""),
                               fg=RED if err else MUTE)
        self.btn.config(state="disabled" if running else "normal")

        # device lists
        on = sorted([(d["name"], ip, d) for ip, d in devices.items() if d["online"]],
                    key=lambda x: tuple(int(p) for p in x[1].split(".")))
        off = sorted([(d["name"], ip, d) for ip, d in devices.items() if not d["online"]],
                     key=lambda x: x[2]["dropped_at"], reverse=True)
        self._fill(self.online, [(n, ip, ago(d["last_seen"])) for n, ip, d in on])
        self._fill(self.dropped, [(n, ip, d["dropped_at"].strftime("%H:%M:%S") + f" ({ago(d['dropped_at'])})")
                                  for n, ip, d in off])
        self.online_title.config(text=f"Online ({len(on)})")
        self.dropped_title.config(text=f"Recently dropped ({len(off)})")

        self.draw_speed(speeds)
        self.draw_ping(pings)
        self.root.after(1000, self.refresh)

    def _fill(self, tree, rows):
        tree.delete(*tree.get_children())
        for r in rows:
            tree.insert("", "end", values=r)

    # ---- stock-ticker style speed graph ----
    def draw_speed(self, speeds):
        c = self.speed_canvas
        c.delete("all")
        w, h = c.winfo_width(), c.winfo_height()
        L, R, T, B = 55, 20, 20, 40
        if not speeds:
            c.create_text(w / 2, h / 2, text="Waiting for first speed test...", fill=MUTE, font=("Sans", 11))
            return
        top = max(max(s[1], s[2]) for s in speeds) * 1.2 or 1
        self._grid(c, w, h, L, R, T, B, top, "Mbps")

        n = len(speeds)
        xs = [L + (w - L - R) * (i / (MAX_SPEED_POINTS - 1)) for i in range(n)]

        def y(v):
            return T + (h - T - B) * (1 - v / top)

        # upload: thin blue line
        if n > 1:
            pts = [coord for i in range(n) for coord in (xs[i], y(speeds[i][2]))]
            c.create_line(*pts, fill=BLUE, width=2, dash=(4, 3))
        # download: green segment if it went up, red if it went down (like a stock chart)
        for i in range(1, n):
            col = GREEN if speeds[i][1] >= speeds[i - 1][1] else RED
            c.create_line(xs[i - 1], y(speeds[i - 1][1]), xs[i], y(speeds[i][1]), fill=col, width=3)
        for i, (ts, down, up) in enumerate(speeds):
            c.create_oval(xs[i] - 4, y(down) - 4, xs[i] + 4, y(down) + 4, fill=TEXT, outline="")
            c.create_text(xs[i], h - B + 14, text=ts.strftime("%H:%M"), fill=MUTE, font=("Sans", 8))

        ts, down, up = speeds[-1]
        change = ""
        if n > 1:
            prev = speeds[-2][1]
            pct = (down - prev) / prev * 100 if prev else 0
            change = f"  {pct:+.1f}%".replace("-0.0%", "+0.0%")
        self.speed_title.config(text=f"Internet speed (last {MAX_SPEED_POINTS} tests)   "
                                     f"Down {down:.1f} Mbps{change}   Up {up:.1f} Mbps")
        c.create_text(w - R, T - 8, anchor="e", fill=MUTE, font=("Sans", 9),
                      text="solid = download (green up / red down)   dashed blue = upload")

    # ---- latency graph ----
    def draw_ping(self, pings):
        c = self.ping_canvas
        c.delete("all")
        w, h = c.winfo_width(), c.winfo_height()
        L, R, T, B = 55, 20, 14, 22
        vals = [p[1] for p in pings if p[1] is not None]
        if not pings:
            c.create_text(w / 2, h / 2, text="Waiting for first ping...", fill=MUTE, font=("Sans", 11))
            return
        top = (max(vals) * 1.3 if vals else 100) or 1
        self._grid(c, w, h, L, R, T, B, top, "ms", lines=2)
        step = (w - L - R) / (MAX_PING_POINTS - 1)
        prev = None
        for i, (ts, ms) in enumerate(pings):
            x = L + i * step
            if ms is None:                                   # no reply: red bar
                c.create_line(x, T, x, h - B, fill=RED, width=2)
                prev = None
                continue
            yv = T + (h - T - B) * (1 - ms / top)
            if prev:
                c.create_line(prev[0], prev[1], x, yv, fill=AMBER, width=2)
            prev = (x, yv)
        lost = sum(1 for p in pings if p[1] is None)
        avg = sum(vals) / len(vals) if vals else 0
        self.ping_title.config(text=f"Latency to Google DNS (8.8.8.8)   avg {avg:.0f} ms   "
                                    f"loss {lost / len(pings) * 100:.0f}%   (last {len(pings) * PING_EVERY // 60} min)")

    def _grid(self, c, w, h, L, R, T, B, top, unit, lines=4):
        for i in range(lines + 1):
            v = top * i / lines
            yy = T + (h - T - B) * (1 - i / lines)
            c.create_line(L, yy, w - R, yy, fill=GRID)
            c.create_text(L - 6, yy, text=f"{v:.0f}", anchor="e", fill=MUTE, font=("Sans", 8))
        c.create_text(12, T + (h - T - B) / 2, text=unit, angle=90, fill=MUTE, font=("Sans", 8))


def main():
    for target in (scanner_loop, pinger_loop, speed_loop):
        threading.Thread(target=target, daemon=True).start()
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
