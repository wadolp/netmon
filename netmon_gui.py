#!/usr/bin/env python3
"""
netmon_gui.py - home network monitor dashboard (Ubuntu / Raspberry Pi OS)

  - DEVICES      nmap -sn scan of your subnet every few seconds, joins/drops logged
  - LATENCY      ping to Google DNS (8.8.8.8) with packet loss
  - SPEED TEST   quick download + upload test every 5 min, or on demand

Setup (one time):   sudo apt install nmap python3-tk
Run:                python3 netmon_gui.py          (sudo shows more devices)
Preview UI:         python3 netmon_gui.py --demo   (sample data, no network)

Optional: names.txt with lines like  192.168.1.233,my_iphone  gives devices
friendly names. It's re-read on every scan, so edits show up live.
Logs: events.csv (joins/drops) and speedtests.csv (speed tests).
"""

import argparse
import time
import tkinter as tk
import tkinter.font as tkfont
from datetime import datetime
from tkinter import ttk

import charts
import netmon_core as core
from speedcheck import format_duration

# ---- palette ------------------------------------------------------------
BG = "#0b0f14"
SURFACE = "#121821"
SURFACE_2 = "#18202b"
BORDER = "#222c38"
GRID = "#1e2833"
TEXT = "#e6edf3"
MUTED = "#8b98a8"
SUBTLE = "#5b6878"
ACCENT = "#4da3ff"
ACCENT_HOVER = "#6cb4ff"
GREEN = "#34d399"
GREEN_FILL = "#10372b"
RED = "#f87171"
AMBER = "#fbbf24"
UPLOAD = "#60a5fa"
SELECT = "#1f3550"


def pick_font(candidates, fallback):
    available = set(tkfont.families())
    return next((f for f in candidates if f in available), fallback)


def ago(ts):
    s = max(0, int((datetime.now() - ts).total_seconds()))
    if s < 60:
        return f"{s}s ago"
    if s < 3600:
        return f"{s // 60}m ago"
    return f"{s // 3600}h {s % 3600 // 60}m ago"


def ip_key(ip):
    try:
        return tuple(int(p) for p in ip.split("."))
    except ValueError:
        return (999, ip)


class Card(tk.Frame):
    """A bordered panel with an optional title row."""

    def __init__(self, parent, app, title=None, **kw):
        super().__init__(parent, bg=SURFACE, highlightbackground=BORDER,
                         highlightthickness=1, **kw)
        self.header = tk.Frame(self, bg=SURFACE)
        self.header.pack(fill="x", padx=16, pady=(14, 8))
        if title:
            tk.Label(self.header, text=title, bg=SURFACE, fg=TEXT,
                     font=app.f_title).pack(side="left")
        self.body = tk.Frame(self, bg=SURFACE)
        self.body.pack(fill="both", expand=True, padx=16, pady=(0, 14))


class Kpi(tk.Frame):
    def __init__(self, parent, app, label):
        super().__init__(parent, bg=SURFACE, highlightbackground=BORDER, highlightthickness=1)
        tk.Label(self, text=label.upper(), bg=SURFACE, fg=SUBTLE,
                 font=app.f_caps).pack(anchor="w", padx=16, pady=(12, 0))
        row = tk.Frame(self, bg=SURFACE)
        row.pack(anchor="w", padx=16)
        self.value = tk.Label(row, text="—", bg=SURFACE, fg=TEXT, font=app.f_kpi)
        self.value.pack(side="left")
        self.unit = tk.Label(row, text="", bg=SURFACE, fg=MUTED, font=app.f_body)
        self.unit.pack(side="left", padx=(6, 0), pady=(10, 0))
        self.sub = tk.Label(self, text=" ", bg=SURFACE, fg=MUTED, font=app.f_small)
        self.sub.pack(anchor="w", padx=16, pady=(0, 12))

    def set(self, value, unit="", sub=" ", color=TEXT, sub_color=MUTED):
        self.value.config(text=value, fg=color)
        self.unit.config(text=unit)
        self.sub.config(text=sub, fg=sub_color)


class App:
    def __init__(self, root, state):
        self.root, self.state = root, state
        root.title("NetMon — Home Network Monitor")
        root.configure(bg=BG)
        root.geometry("1360x860")
        root.minsize(1080, 700)

        sans = pick_font(["Inter", "Ubuntu", "Cantarell", "Noto Sans", "DejaVu Sans"], "Helvetica")
        mono = pick_font(["JetBrains Mono", "Ubuntu Mono", "Noto Sans Mono", "DejaVu Sans Mono"], "Courier")
        self.sans, self.mono = sans, mono
        self.f_brand = (sans, 17, "bold")
        self.f_title = (sans, 12, "bold")
        self.f_body = (sans, 10)
        self.f_small = (sans, 9)
        self.f_caps = (sans, 8, "bold")
        self.f_kpi = (sans, 22, "bold")
        self.f_mono = (mono, 10)
        self.f_axis = (sans, 8)

        self.filter = tk.StringVar(value="all")
        self.search = tk.StringVar()
        self.sort_col, self.sort_rev = "status", False
        self._speed_sig = self._ping_sig = None
        self._speed_hits = []           # (x, result) for hover tooltips
        self._style()
        self._build()
        self.search.trace_add("write", lambda *_: self._refresh_devices(force=True))
        self.refresh()

    # ---- ttk styling -----------------------------------------------------
    def _style(self):
        s = ttk.Style()
        s.theme_use("clam")
        s.configure("Treeview", background=SURFACE, fieldbackground=SURFACE, foreground=TEXT,
                    rowheight=30, borderwidth=0, font=self.f_body)
        s.configure("Treeview.Heading", background=SURFACE_2, foreground=MUTED, relief="flat",
                    font=self.f_caps, padding=(8, 7), borderwidth=0)
        s.map("Treeview.Heading", background=[("active", BORDER)])
        s.map("Treeview", background=[("selected", SELECT)], foreground=[("selected", TEXT)])
        s.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        s.configure("Dark.Vertical.TScrollbar", background=BORDER, troughcolor=SURFACE,
                    bordercolor=SURFACE, arrowcolor=MUTED, lightcolor=BORDER, darkcolor=BORDER,
                    gripcount=0, arrowsize=12)
        s.map("Dark.Vertical.TScrollbar", background=[("active", SUBTLE)])

    # ---- layout ----------------------------------------------------------
    def _build(self):
        root = self.root
        # header
        head = tk.Frame(root, bg=BG)
        head.pack(fill="x", padx=24, pady=(18, 14))
        brand = tk.Frame(head, bg=BG)
        brand.pack(side="left")
        logo = tk.Canvas(brand, width=30, height=30, bg=BG, highlightthickness=0)
        logo.create_oval(3, 3, 27, 27, outline=ACCENT, width=2)
        logo.create_oval(10, 10, 20, 20, fill=ACCENT, outline="")
        logo.pack(side="left", padx=(0, 10))
        tk.Label(brand, text="NetMon", bg=BG, fg=TEXT, font=self.f_brand).pack(side="left")
        tk.Label(brand, text="  Home network operations", bg=BG, fg=MUTED,
                 font=self.f_body).pack(side="left", pady=(5, 0))

        self.pill = tk.Label(head, text="  CHECKING  ", bg=SURFACE_2, fg=MUTED,
                             font=self.f_caps, padx=10, pady=5)
        self.pill.pack(side="right")
        self.head_info = tk.Label(head, text="", bg=BG, fg=MUTED, font=self.f_body)
        self.head_info.pack(side="right", padx=14)

        # KPI row
        kpis = tk.Frame(root, bg=BG)
        kpis.pack(fill="x", padx=24)
        self.k_net = Kpi(kpis, self, "Internet")
        self.k_down = Kpi(kpis, self, "Download")
        self.k_up = Kpi(kpis, self, "Upload")
        self.k_dev = Kpi(kpis, self, "Devices online")
        self.k_loss = Kpi(kpis, self, "Packet loss")
        for i, k in enumerate((self.k_net, self.k_down, self.k_up, self.k_dev, self.k_loss)):
            kpis.columnconfigure(i, weight=1, uniform="kpi")
            k.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 12, 0))

        # main grid
        main = tk.Frame(root, bg=BG)
        main.pack(fill="both", expand=True, padx=24, pady=(14, 0))
        main.columnconfigure(0, weight=3, uniform="main")
        main.columnconfigure(1, weight=2, uniform="main")
        main.rowconfigure(0, weight=3)
        main.rowconfigure(1, weight=2)

        # speed card
        sc = Card(main, self, "Internet speed")
        sc.grid(row=0, column=0, sticky="nsew", padx=(0, 12), pady=(0, 12))
        self.btn = tk.Button(sc.header, text="Run speed test", command=self._run_test,
                             bg=ACCENT, fg="#06121f", activebackground=ACCENT_HOVER,
                             activeforeground="#06121f", disabledforeground="#33475e",
                             relief="flat", bd=0, padx=14, pady=6, cursor="hand2",
                             font=(self.sans, 10, "bold"), highlightthickness=0)
        self.btn.pack(side="right")
        self.speed_state = tk.Label(sc.header, text="", bg=SURFACE, fg=MUTED, font=self.f_small)
        self.speed_state.pack(side="right", padx=12)
        legend = tk.Frame(sc.header, bg=SURFACE)
        legend.pack(side="left", padx=16)
        for color, name, dash in ((GREEN, "Download", None), (UPLOAD, "Upload", (4, 3)),
                                  (RED, "Failed test", "x")):
            c = tk.Canvas(legend, width=18, height=12, bg=SURFACE, highlightthickness=0)
            if dash == "x":
                c.create_line(5, 2, 13, 10, fill=color, width=2)
                c.create_line(5, 10, 13, 2, fill=color, width=2)
            else:
                c.create_line(1, 6, 17, 6, fill=color, width=2, dash=dash)
            c.pack(side="left")
            tk.Label(legend, text=name, bg=SURFACE, fg=MUTED, font=self.f_small).pack(side="left", padx=(3, 10))
        self.speed_canvas = tk.Canvas(sc.body, bg=SURFACE, highlightthickness=0, height=260)
        self.speed_canvas.pack(fill="both", expand=True)
        self.speed_canvas.bind("<Configure>", lambda e: self._invalidate("speed"))
        self.speed_canvas.bind("<Motion>", self._speed_hover)
        self.speed_canvas.bind("<Leave>", lambda e: self.speed_canvas.delete("tip"))

        # latency card
        lc = Card(main, self, "Latency to Google DNS")
        lc.grid(row=1, column=0, sticky="nsew", padx=(0, 12), pady=(0, 12))
        self.ping_info = tk.Label(lc.header, text="", bg=SURFACE, fg=MUTED, font=self.f_small)
        self.ping_info.pack(side="right")
        self.ping_canvas = tk.Canvas(lc.body, bg=SURFACE, highlightthickness=0, height=150)
        self.ping_canvas.pack(fill="both", expand=True)
        self.ping_canvas.bind("<Configure>", lambda e: self._invalidate("ping"))

        # devices card
        dc = Card(main, self, "Devices")
        dc.grid(row=0, column=1, rowspan=2, sticky="nsew", pady=(0, 12))
        self.dev_count = tk.Label(dc.header, text="", bg=SURFACE, fg=MUTED, font=self.f_small)
        self.dev_count.pack(side="left", padx=10, pady=(2, 0))
        tools = tk.Frame(dc.body, bg=SURFACE)
        tools.pack(fill="x", pady=(0, 10))
        sbox = tk.Frame(tools, bg=SURFACE_2, highlightbackground=BORDER, highlightthickness=1)
        sbox.pack(side="left", fill="x", expand=True)
        tk.Label(sbox, text="⌕", bg=SURFACE_2, fg=SUBTLE, font=(self.sans, 12)).pack(side="left", padx=(8, 2))
        entry = tk.Entry(sbox, textvariable=self.search, bg=SURFACE_2, fg=TEXT, insertbackground=TEXT,
                         relief="flat", font=self.f_body, highlightthickness=0)
        entry.pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 8))
        self._placeholder(entry, "Search name, hostname or IP")
        seg = tk.Frame(tools, bg=SURFACE_2, highlightbackground=BORDER, highlightthickness=1)
        seg.pack(side="right", padx=(10, 0))
        self.seg_btns = {}
        for key, text in (("all", "All"), ("online", "Online"), ("offline", "Offline")):
            b = tk.Label(seg, text=text, bg=SURFACE_2, fg=MUTED, font=self.f_small,
                         padx=12, pady=6, cursor="hand2")
            b.pack(side="left")
            b.bind("<Button-1>", lambda e, k=key: self._set_filter(k))
            self.seg_btns[key] = b
        self._set_filter("all")

        tree_wrap = tk.Frame(dc.body, bg=SURFACE)
        tree_wrap.pack(fill="both", expand=True)
        cols = (("name", "DEVICE", 120), ("ip", "IP ADDRESS", 118), ("seen", "LAST SEEN", 128))
        self.tree = ttk.Treeview(tree_wrap, columns=[c[0] for c in cols], show="tree headings",
                                 selectmode="browse")
        self.dots = {"online": self._dot(GREEN), "offline": self._dot(RED)}
        self.tree.heading("#0", text="STATUS", anchor="w", command=lambda: self._sort_by("status"))
        self.tree.column("#0", width=100, minwidth=100, stretch=False, anchor="w")
        for key, head, width in cols:
            self.tree.heading(key, text=head, anchor="w", command=lambda k=key: self._sort_by(k))
            self.tree.column(key, width=width, minwidth=width if key != "name" else 90,
                             anchor="w", stretch=(key == "name"))
        self.tree.tag_configure("online", foreground=TEXT)
        self.tree.tag_configure("offline", foreground=MUTED)
        self.tree.tag_configure("odd", background="#141b25")
        sb = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.tree.yview,
                           style="Dark.Vertical.TScrollbar")

        def autohide(first, last):          # only show the scrollbar when it's needed
            if float(first) <= 0 and float(last) >= 1:
                sb.pack_forget()
            elif not sb.winfo_ismapped():
                sb.pack(side="right", fill="y", before=self.tree)
            sb.set(first, last)

        self.tree.configure(yscrollcommand=autohide)
        self.tree.pack(side="left", fill="both", expand=True)
        self.empty_lbl = tk.Label(tree_wrap, text="", bg=SURFACE, fg=SUBTLE, font=self.f_body)
        self._dev_sig = None

        # footer
        foot = tk.Frame(root, bg=BG)
        foot.pack(fill="x", padx=24, pady=(0, 12))
        self.foot_left = tk.Label(foot, text="", bg=BG, fg=SUBTLE, font=self.f_small)
        self.foot_left.pack(side="left")
        self.foot_right = tk.Label(foot, text="Logs: events.csv · speedtests.csv",
                                   bg=BG, fg=SUBTLE, font=self.f_small)
        self.foot_right.pack(side="right")

    def _dot(self, color, size=10):
        """A small filled circle; unset pixels stay transparent so it works on striped rows."""
        img = tk.PhotoImage(width=size, height=size)
        c, r2 = (size - 1) / 2, (size / 2) ** 2
        for yy in range(size):
            for xx in range(size):
                if (xx - c) ** 2 + (yy - c) ** 2 <= r2:
                    img.put(color, to=(xx, yy, xx + 1, yy + 1))
        return img

    def _placeholder(self, entry, text):
        def show(_=None):
            if not self.search.get():
                entry.config(fg=SUBTLE)
                entry.insert(0, text)
                self._ph_active = True

        def hide(_=None):
            if getattr(self, "_ph_active", False):
                self._ph_active = False
                entry.delete(0, "end")
                entry.config(fg=TEXT)

        entry.bind("<FocusIn>", hide)
        entry.bind("<FocusOut>", show)
        self._ph_text = text
        show()

    def _query(self):
        q = self.search.get().strip().lower()
        return "" if getattr(self, "_ph_active", False) or q == self._ph_text.lower() else q

    def _set_filter(self, key):
        self.filter.set(key)
        for k, b in self.seg_btns.items():
            b.config(bg=SELECT if k == key else SURFACE_2, fg=TEXT if k == key else MUTED)
        if hasattr(self, "tree"):
            self._refresh_devices(force=True)

    def _sort_by(self, col):
        self.sort_rev = not self.sort_rev if self.sort_col == col else False
        self.sort_col = col
        self._refresh_devices(force=True)

    def _run_test(self):
        if self.state.request_speed_test():
            self.btn.config(state="disabled", text="Testing…")
            self.speed_state.config(text="starting test", fg=ACCENT)

    def _invalidate(self, which):
        if which == "speed":
            self._speed_sig = None
        else:
            self._ping_sig = None

    # ---- refresh loop ----------------------------------------------------
    def refresh(self):
        st = self.state
        with st.lock:
            self.snap = dict(
                devices={ip: dict(d) for ip, d in st.devices.items()},
                pings=list(st.pings), speeds=list(st.speeds), subnet=st.subnet,
                last_scan=st.last_scan, scan_error=st.scan_error, ping_error=st.ping_error,
                speed_status=st.speed_status, speed_error=st.speed_error,
                phase=st.speed_phase, running=st.speed_running,
                cooldown=st.cooldown_until, next_at=st.next_speed_at,
                speed_version=st.speed_version)
        try:
            self._refresh_header()
            self._refresh_speed_controls()
            self._refresh_devices()
            self._draw_speed()
            self._draw_ping()
        finally:
            self.root.after(1000, self.refresh)

    def _refresh_header(self):
        s = self.snap
        pings = s["pings"]
        last = pings[-1][1] if pings else "?"
        if s["ping_error"]:
            self.pill.config(text="●  UNKNOWN", bg=SURFACE_2, fg=AMBER)
            self.k_net.set("n/a", sub="ping unavailable", color=AMBER, sub_color=AMBER)
        elif last is None:
            self.pill.config(text="●  OFFLINE", bg="#3a1517", fg=RED)
            self.k_net.set("Offline", sub="no reply from 8.8.8.8", color=RED, sub_color=RED)
        elif last == "?":
            self.pill.config(text="●  CHECKING", bg=SURFACE_2, fg=MUTED)
            self.k_net.set("…", sub="waiting for first ping")
        else:
            self.pill.config(text="●  ONLINE", bg="#0f2e24", fg=GREEN)
            color = GREEN if last < 60 else AMBER if last < 150 else RED
            self.k_net.set(f"{last:.0f}", "ms", "latency to 8.8.8.8", color=color)

        scan = f"scanned {ago(s['last_scan'])}" if s["last_scan"] else "first scan running…"
        self.head_info.config(text=f"Subnet {s['subnet']}   ·   {scan}")

        ok = [r for r in s["speeds"] if r.ok]
        if ok:
            cur = ok[-1]
            chg = charts.pct_change(ok[-2].download, cur.download) if len(ok) > 1 else None
            sub = f"{chg:+.1f}% vs previous" if chg is not None else f"tested {cur.timestamp:%H:%M}"
            self.k_down.set(f"{cur.download:.1f}", "Mbps", sub,
                            sub_color=(GREEN if (chg or 0) >= 0 else RED) if chg is not None else MUTED)
            self.k_up.set(f"{cur.upload:.1f}", "Mbps", f"tested {cur.timestamp:%H:%M}")
        else:
            self.k_down.set("—", "Mbps", "no tests yet")
            self.k_up.set("—", "Mbps", "no tests yet")

        devs = s["devices"].values()
        on = sum(1 for d in devs if d["online"])
        off = len(s["devices"]) - on
        self.k_dev.set(str(on), "", f"{off} recently dropped" if off else "none dropped",
                       sub_color=RED if off else MUTED)

        if pings:
            lost = sum(1 for p in pings if p[1] is None)
            loss = lost / len(pings) * 100
            self.k_loss.set(f"{loss:.0f}", "%", f"last {len(pings) * core.PING_EVERY // 60 or 1} min",
                            color=GREEN if loss == 0 else AMBER if loss < 5 else RED)
        else:
            self.k_loss.set("—", "%", "waiting")

        problems = [e for e in (s["scan_error"], s["ping_error"]) if e]
        if problems:
            self.foot_left.config(text="⚠  " + "   ·   ".join(problems), fg=AMBER)
        else:
            n = s["next_at"] - time.time()
            nxt = f"Next automatic speed test in {format_duration(n)}" if n > 0 and not s["running"] else ""
            self.foot_left.config(text=nxt, fg=SUBTLE)

    def _refresh_speed_controls(self):
        s = self.snap
        now = time.time()
        if s["running"]:
            phase = s["phase"] or "starting"
            self.btn.config(state="disabled", text="Testing…")
            self.speed_state.config(text=f"● measuring {phase}", fg=ACCENT)
        elif now < s["cooldown"]:
            self.btn.config(state="disabled", text="Run speed test")
            self.speed_state.config(text=f"rate limited · retry in {format_duration(s['cooldown'] - now)}",
                                    fg=AMBER)
        else:
            self.btn.config(state="normal", text="Run speed test")
            if s["speed_error"]:
                self.speed_state.config(text=f"✕ {s['speed_error']}", fg=RED)
            else:
                self.speed_state.config(text=s["speed_status"], fg=MUTED)

    def _refresh_devices(self, force=False):
        s = getattr(self, "snap", None)
        if s is None:
            return
        q, flt = self._query(), self.filter.get()
        rows = []
        for ip, d in s["devices"].items():
            if flt == "online" and not d["online"] or flt == "offline" and d["online"]:
                continue
            hay = f"{d['name']} {d.get('host', '')} {ip}".lower()
            if q and q not in hay:
                continue
            if d["online"]:
                rows.append(("  Online", d["name"], ip, ago(d["last_seen"]), "online", d, 0))
            else:
                rows.append(("  Offline", d["name"], ip, f"dropped {ago(d['dropped_at'])}",
                             "offline", d, 1))
        keys = {
            "status": lambda r: (r[6], ip_key(r[2])),
            "name": lambda r: r[1].lower(),
            "ip": lambda r: ip_key(r[2]),
            "seen": lambda r: -(r[5]["last_seen"] if r[6] == 0 else r[5]["dropped_at"]).timestamp(),
        }
        rows.sort(key=keys[self.sort_col], reverse=self.sort_rev)
        sig = tuple(r[:5] for r in rows)
        if sig == self._dev_sig and not force:
            return
        self._dev_sig = sig
        sel = self.tree.selection()
        sel_ip = self.tree.set(sel[0], "ip") if sel else None
        self.tree.delete(*self.tree.get_children())
        for i, r in enumerate(rows):
            tags = (r[4],) + (("odd",) if i % 2 else ())
            iid = self.tree.insert("", "end", text=r[0], image=self.dots[r[4]],
                                   values=r[1:4], tags=tags)
            if r[2] == sel_ip:
                self.tree.selection_set(iid)
        total = len(s["devices"])
        self.dev_count.config(text=f"{len(rows)} of {total}" if (q or flt != "all") else f"{total} total")
        if not rows:
            msg = ("No devices match your filter" if total else
                   "Scanning your network…" if not s["scan_error"] else s["scan_error"])
            self.empty_lbl.config(text=msg)
            self.empty_lbl.place(relx=0.5, rely=0.3, anchor="center")
        else:
            self.empty_lbl.place_forget()
        self.tree.heading("#0", text="STATUS" + self._arrow("status"))
        for col, head in (("name", "DEVICE"), ("ip", "IP ADDRESS"), ("seen", "LAST SEEN")):
            self.tree.heading(col, text=head + self._arrow(col))

    def _arrow(self, col):
        return ("  ▼" if self.sort_rev else "  ▲") if col == self.sort_col else ""

    # ---- charts ----------------------------------------------------------
    def _grid(self, c, p, unit, lines=4):
        for i in range(lines + 1):
            v = p.top * i / lines
            yy = p.y(v)
            c.create_line(p.L, yy, p.w - p.R, yy, fill=GRID)
            c.create_text(p.L - 10, yy, text=charts.fmt_axis(v), anchor="e", fill=SUBTLE, font=self.f_axis)
        c.create_text(p.L - 10, p.T - 18, text=unit, anchor="e", fill=SUBTLE, font=self.f_axis)

    def _draw_speed(self):
        c = self.speed_canvas
        w, h = c.winfo_width(), c.winfo_height()
        s = self.snap
        sig = (s["speed_version"], s["running"], s["phase"], w, h)
        if sig == self._speed_sig:
            return
        self._speed_sig = sig
        c.delete("all")
        self._speed_hits = []
        speeds = s["speeds"]
        if w < 50 or h < 50:
            return
        if not speeds:
            msg = "Running first speed test…" if s["running"] else "Waiting for first speed test…"
            c.create_text(w / 2, h / 2, text=msg, fill=MUTED, font=self.f_body)
            return
        ok = [r for r in speeds if r.ok]
        peak = max((max(r.download, r.upload) for r in ok), default=0)
        p = charts.Plot(w, h, pad=(56, 22, 30, 34), slots=core.MAX_SPEED_POINTS,
                        top=charts.nice_ceiling(peak * 1.1))
        self._grid(c, p, "Mbps")
        n = len(speeds)
        xs = [p.x(i) for i in range(n)]
        okpts = [(xs[i], r) for i, r in enumerate(speeds) if r.ok]

        # download area + line (smooth), upload dashed line
        if len(okpts) > 1:
            area = [okpts[0][0], p.baseline]
            for x, r in okpts:
                area += [x, p.y(r.download)]
            area += [okpts[-1][0], p.baseline]
            c.create_polygon(*area, fill=GREEN_FILL, outline="")
            c.create_line(*[v for x, r in okpts for v in (x, p.y(r.upload))],
                          fill=UPLOAD, width=2, dash=(5, 3), smooth=True)
            c.create_line(*[v for x, r in okpts for v in (x, p.y(r.download))],
                          fill=GREEN, width=2.5, smooth=True)
        for x, r in okpts:
            c.create_oval(x - 3, p.y(r.upload) - 3, x + 3, p.y(r.upload) + 3, fill=SURFACE, outline=UPLOAD, width=2)
            c.create_oval(x - 4, p.y(r.download) - 4, x + 4, p.y(r.download) + 4,
                          fill=SURFACE, outline=GREEN, width=2)
        # failed tests: red X on the baseline with a faint marker line
        for i, r in enumerate(speeds):
            if not r.ok:
                x, y = xs[i], p.baseline - 10
                c.create_line(x, p.T, x, p.baseline, fill="#3a1d22", dash=(2, 3))
                c.create_line(x - 5, y - 5, x + 5, y + 5, fill=RED, width=2)
                c.create_line(x - 5, y + 5, x + 5, y - 5, fill=RED, width=2)
        # latest value callout
        if okpts:
            x, r = okpts[-1]
            y = p.y(r.download)
            label = f"{r.download:.1f}"
            tx = min(x + 10, p.w - p.R - 40)
            c.create_rectangle(tx - 2, y - 22, tx + 8 * len(label) + 10, y - 6, fill=GREEN, outline="")
            c.create_text(tx + 4, y - 14, text=label, anchor="w", fill="#04140d", font=self.f_caps)
        # x labels
        stride = charts.label_stride(n, p.inner_w, 70)
        for i, r in enumerate(speeds):
            if (n - 1 - i) % stride == 0:
                anchor = "e" if xs[i] + 30 > p.w else "w" if xs[i] - 30 < 0 else "center"
                c.create_text(xs[i], p.baseline + 16, text=r.timestamp.strftime("%H:%M:%S"),
                              anchor=anchor, fill=SUBTLE, font=self.f_axis)
            self._speed_hits.append((xs[i], r, p))
        # in-progress placeholder at the next slot
        if s["running"] and n < core.MAX_SPEED_POINTS:
            x = p.x(n)
            c.create_line(x, p.T, x, p.baseline, fill=ACCENT, dash=(3, 3))
            c.create_text(x, p.T - 8, text="testing…", fill=ACCENT, font=self.f_axis)

    def _speed_hover(self, e):
        c = self.speed_canvas
        c.delete("tip")
        if not self._speed_hits:
            return
        x, r, p = min(self._speed_hits, key=lambda t: abs(t[0] - e.x))
        if abs(x - e.x) > 30:
            return
        lines = [r.timestamp.strftime("%b %d  %H:%M:%S")]
        if r.ok:
            lines += [f"↓ {r.download:.1f} Mbps", f"↑ {r.upload:.1f} Mbps"]
        else:
            lines += ["Test failed", r.error[:48]]
        c.create_line(x, p.T, x, p.baseline, fill=BORDER, tags="tip")
        tw = max(len(l) for l in lines) * 7 + 20
        th = len(lines) * 17 + 12
        tx = x + 12 if x + 12 + tw < p.w else x - 12 - tw
        ty = p.T + 4
        c.create_rectangle(tx, ty, tx + tw, ty + th, fill=SURFACE_2, outline=BORDER, tags="tip")
        for i, l in enumerate(lines):
            color = TEXT if i == 0 else (GREEN if l.startswith("↓") else UPLOAD if l.startswith("↑") else RED)
            c.create_text(tx + 10, ty + 14 + i * 17, text=l, anchor="w", fill=color,
                          font=self.f_small if i else self.f_caps, tags="tip")

    def _draw_ping(self):
        c = self.ping_canvas
        w, h = c.winfo_width(), c.winfo_height()
        pings = self.snap["pings"]
        sig = (len(pings), pings[-1] if pings else None, self.snap["ping_error"], w, h)
        if sig == self._ping_sig:
            return
        self._ping_sig = sig
        c.delete("all")
        if w < 50 or h < 40:
            return
        if not pings:
            msg = self.snap["ping_error"] or "Waiting for first ping…"
            c.create_text(w / 2, h / 2, text=msg, fill=MUTED, font=self.f_body)
            self.ping_info.config(text="")
            return
        vals = [ms for _, ms in pings if ms is not None]
        p = charts.Plot(w, h, pad=(56, 22, 24, 22), slots=core.MAX_PING_POINTS,
                        top=charts.nice_ceiling(max(vals) * 1.15 if vals else 0, 2))
        self._grid(c, p, "ms", lines=2)
        seg = []
        for i, (ts, ms) in enumerate(pings):
            x = p.x(i)
            if ms is None:
                if len(seg) > 2:
                    c.create_line(*seg, fill=AMBER, width=2)
                seg = []
                c.create_rectangle(x - 1.5, p.T, x + 1.5, p.baseline, fill="#5a2328", outline="")
                continue
            seg += [x, p.y(ms)]
        if len(seg) > 2:
            c.create_line(*seg, fill=AMBER, width=2)
        elif len(seg) == 2:
            c.create_oval(seg[0] - 2, seg[1] - 2, seg[0] + 2, seg[1] + 2, fill=AMBER, outline="")
        c.create_text(p.L, p.baseline + 12, text=pings[0][0].strftime("%H:%M:%S"),
                      anchor="w", fill=SUBTLE, font=self.f_axis)
        c.create_text(p.w - p.R, p.baseline + 12, text="now", anchor="e", fill=SUBTLE, font=self.f_axis)
        avg = sum(vals) / len(vals) if vals else 0
        jitter = (sum(abs(a - b) for a, b in zip(vals, vals[1:])) / (len(vals) - 1)) if len(vals) > 1 else 0
        lost = len(pings) - len(vals)
        self.ping_info.config(text=f"avg {avg:.0f} ms   ·   jitter {jitter:.0f} ms   ·   "
                                   f"{lost} lost of {len(pings)}")


# ==========================================================================
# Demo data (python3 netmon_gui.py --demo) - preview the UI with no network
# ==========================================================================
def seed_demo(state):
    import random
    from datetime import timedelta
    from speedcheck import SpeedResult
    rnd = random.Random(7)
    now = datetime.now()
    state.subnet = "192.168.1.0/24"
    state.last_scan = now - timedelta(seconds=3)
    devs = [("192.168.1.1", "XCI55AX.mynetworksettings.com", True), ("192.168.1.235", "william-and-claw", True),
            ("192.168.1.20", "living-room-tv", True), ("192.168.1.42", "raspberrypi", True),
            ("192.168.1.57", "office-printer", True), ("192.168.1.88", "nest-thermostat", True),
            ("192.168.1.151", "unknown", False), ("192.168.1.233", "iPhone", False)]
    for i, (ip, name, online) in enumerate(devs):
        state.devices[ip] = dict(name=name, host=name, first_seen=now - timedelta(hours=2),
                                 last_seen=now - timedelta(seconds=3 if online else 240 + i * 30),
                                 misses=0 if online else 3, online=online,
                                 dropped_at=None if online else now - timedelta(seconds=180 + i * 40))
    for i in range(core.MAX_PING_POINTS):
        ms = None if i in (31,) else max(8, rnd.gauss(34, 6) + (120 if i in (8, 26) else 0))
        state.pings.append((now - timedelta(seconds=(core.MAX_PING_POINTS - i) * 5), ms))
    downs = [79.8, 72.5, 82.1, 78.9, 71.6, 85.7, 88.2, 84.0, None, 86.9, 90.3]
    for i, d in enumerate(downs):
        ts = now - timedelta(minutes=(len(downs) - i) * 5)
        if d is None:
            state.speeds.append(SpeedResult(ts, error="download failed: connection timed out"))
        else:
            state.speeds.append(SpeedResult(ts, d, rnd.uniform(8.6, 9.6)))
    state.speed_status = f"last test {state.speeds[-1].timestamp:%H:%M:%S}"
    state.next_speed_at = time.time() + 252


def demo_run(on_phase):
    import random
    from speedcheck import SpeedResult
    for phase in ("download", "upload"):
        on_phase(phase)
        time.sleep(1.5)
    return SpeedResult(datetime.now(), random.uniform(80, 92), random.uniform(8.5, 9.8))


def main():
    ap = argparse.ArgumentParser(description="Home network monitor dashboard")
    ap.add_argument("--demo", action="store_true", help="show sample data instead of scanning")
    args = ap.parse_args()
    if args.demo:
        seed_demo(core.STATE)
        import threading
        threading.Thread(target=core.speed_loop, args=(core.STATE, demo_run), daemon=True).start()
    else:
        core.start_background_threads(core.STATE)
    root = tk.Tk()
    App(root, core.STATE)
    root.mainloop()


if __name__ == "__main__":
    main()
