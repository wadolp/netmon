# NetMon — home network monitor

A lightweight network-operations dashboard for Ubuntu / Raspberry Pi OS. It runs in
pure Python plus Tk with **no pip installs**.

![NetMon dashboard](docs/screenshot.png)

| Panel | What it shows |
|---|---|
| **KPI strip** | Internet status & latency, latest download/upload (with % change), devices online, packet loss |
| **Internet speed** | Last 12 speed tests (download area + upload line). Failed tests are marked ✕; hover a point for details |
| **Latency** | Ping to Google DNS (8.8.8.8) over the last 5 min, with avg, jitter, and loss |
| **Devices** | Live `nmap -sn` scan of your subnet. Search, filter (All / Online / Offline), and sort by any column |

## Setup & run

```bash
sudo apt install nmap python3-tk iputils-ping
python3 netmon_gui.py          # sudo python3 netmon_gui.py finds more devices (ARP scan)
python3 netmon_gui.py --demo   # preview the UI with sample data, no network needed
```

Optional: create `names.txt` with lines like `192.168.1.233,my_iphone` to give devices
friendly names. It's re-read on every scan.

Logs: `events.csv` (device joins/drops) and `speedtests.csv` (one row per successful test;
the graph reloads from it on startup).

There's also `netmon.py`, a terminal-only monitor that pings the devices in `devices.txt`.

## Speed test

`speedcheck.py` uses Cloudflare's public speed endpoints (the same ones speed.cloudflare.com uses).
Each of 2 streams runs for 4 s and makes **one** request per phase, which keeps it well under
Cloudflare's rate limits. If Cloudflare still answers HTTP 429, NetMon honors `Retry-After`
(default 30 min) and pauses tests until then. Other failures are retried with backoff
(1 → 2 → 4 min, capped at 5 min). You can also run it standalone with `python3 speedcheck.py`.

Settings (intervals, streams, subnet, and so on) are at the top of `netmon_core.py`.

## Tests

```bash
python3 -m unittest discover -s tests -t .
```

## Layout

```
netmon_gui.py    Tk dashboard (UI only)
netmon_core.py   settings, shared state, nmap scanner, pinger, speed-test scheduler
speedcheck.py    dependency-free download/upload speed test
charts.py        chart scaling helpers
netmon.py        simple terminal monitor
tests/           unit tests (stdlib unittest)
```
