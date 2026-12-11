#!/usr/bin/env python3
"""
netmon.py - a tiny network monitor (starter version)

What it does:
  1. Reads a list of devices from devices.txt  (one per line:  name,ip)
  2. Pings each device every CHECK_EVERY seconds
  3. Prints a live status table (UP/DOWN + latency)
  4. Logs every UP->DOWN or DOWN->UP change to events.csv with a timestamp

Run:   python netmon.py
Stop:  Ctrl+C

No installs needed. Works on Windows, Mac, Linux, and Raspberry Pi.
"""

import csv
import os
import platform
import re
import subprocess
import time
from datetime import datetime

import speedcheck

# ---- settings you can change -------------------------------------------
DEVICES_FILE = "devices.txt"
EVENTS_FILE = "events.csv"
CHECK_EVERY = 10        # seconds between rounds of pings
PING_TIMEOUT = 1        # seconds to wait for each reply
# -------------------------------------------------------------------------

IS_WINDOWS = platform.system() == "Windows"


def load_devices(path):
    """Read devices.txt and return a list of (name, ip) pairs."""
    if not os.path.exists(path):
        # First run: create an example file so you have something to edit.
        with open(path, "w") as f:
            f.write("# name,ip   <- lines starting with # are ignored\n")
            f.write("router,192.168.1.1\n")
            f.write("google_dns,8.8.8.8\n")
            f.write("cloudflare_dns,1.1.1.1\n")
        print(f"Created {path} - edit it to add your own devices.")

    devices = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "," not in line:
                print(f"Skipping malformed line in {path}: {line!r} (expected name,ip)")
                continue
            name, ip = [part.strip() for part in line.split(",", 1)]
            devices.append((name, ip))
    return devices


def ping(ip):
    """Ping once. Return latency in ms if it answered, or None if it didn't."""
    if IS_WINDOWS:
        cmd = ["ping", "-n", "1", "-w", str(PING_TIMEOUT * 1000), ip]
    else:
        cmd = ["ping", "-c", "1", "-W", str(PING_TIMEOUT), ip]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=PING_TIMEOUT + 3)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None

    # Pull the time out of output like "time=12.3 ms" or "time<1ms"
    match = re.search(r"time[=<]\s*([\d.]+)", result.stdout)
    return float(match.group(1)) if match else 0.0


def log_event(name, ip, status, latency):
    """Append one status change to events.csv."""
    new_file = not os.path.exists(EVENTS_FILE)
    with open(EVENTS_FILE, "a", newline="") as f:
        writer = csv.writer(f)
        if new_file:
            writer.writerow(["timestamp", "device", "ip", "status", "latency_ms"])
        writer.writerow([datetime.now().isoformat(timespec="seconds"),
                         name, ip, status, latency if latency is not None else ""])

def run_speedtest():
    """Quick speed test (no extra installs). Returns a speedcheck.SpeedResult."""
    return speedcheck.run_speedtest()

def main():
    devices = load_devices(DEVICES_FILE)

    last_status = {}   # remembers each device's last status so we only log changes

    print(f"Monitoring {len(devices)} devices every {CHECK_EVERY}s. Ctrl+C to stop.\n")
    while True:
        print(datetime.now().strftime("%H:%M:%S"))
        for name, ip in devices:
            latency = ping(ip)
            status = "UP" if latency is not None else "DOWN"

            shown = f"{latency:.1f} ms" if latency is not None else "-"
            print(f"  {status:5} {name:18} {ip:16} {shown}")

            # Log only when something changes (or the first time we see it)
            if last_status.get(name) != status:
                if last_status.get(name) is not None:
                    print("running speed test")
                    r = run_speedtest()
                    if r.ok:
                        print(f"Download speed: {r.download:.1f} Mbps   Upload speed: {r.upload:.1f} Mbps")
                    else:
                        print(f"Speed test failed: {r.error}")
                    print(f" ****Alert: {name} went {status} ****")
                log_event(name, ip, status, latency)
                last_status[name] = status
        print()
        time.sleep(CHECK_EVERY)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
