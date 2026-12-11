"""charts.py - small helpers for drawing clean line charts on a Tk Canvas."""

import math


def nice_ceiling(value, lines=4):
    """Round `value` up to a 'nice' axis maximum divisible into `lines` steps
    (e.g. 87 -> 100, 9.1 -> 10, 0 -> 1)."""
    if value is None or value <= 0 or math.isnan(value):
        return float(lines)
    raw_step = value / lines
    mag = 10 ** math.floor(math.log10(raw_step))
    for m in (1, 2, 2.5, 5, 10):
        if raw_step <= m * mag + 1e-12:
            return m * mag * lines
    return 10 * mag * lines


def fmt_axis(v):
    return f"{v:.0f}" if v >= 10 or v == int(v) else f"{v:.1f}"


def label_stride(n, width_px, label_px=64):
    """Show every k-th x label so they never overlap."""
    if n <= 1 or width_px <= 0:
        return 1
    fits = max(1, int(width_px // label_px))
    return max(1, math.ceil(n / fits))


def pct_change(prev, cur):
    if prev is None or cur is None or prev == 0:
        return None
    return (cur - prev) / prev * 100


class Plot:
    """Maps data coordinates to canvas pixels inside a padded plot area."""

    def __init__(self, width, height, pad=(52, 16, 18, 30), slots=10, top=1.0):
        self.L, self.R, self.T, self.B = pad
        self.w, self.h = width, height
        self.slots = max(2, slots)
        self.top = top or 1.0

    @property
    def inner_w(self):
        return max(1, self.w - self.L - self.R)

    @property
    def inner_h(self):
        return max(1, self.h - self.T - self.B)

    def x(self, i):
        return self.L + self.inner_w * i / (self.slots - 1)

    def y(self, v):
        v = max(0.0, min(v, self.top))
        return self.T + self.inner_h * (1 - v / self.top)

    @property
    def baseline(self):
        return self.T + self.inner_h
