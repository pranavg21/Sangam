"""SVG geometry and labels for the committed daily time series. Never used to compute balances."""

import math

from desk.queries import totals
from desk.templatetags.presentation import inr


def curve(points):
    """Monotone horizontal tangents prevent a decorative curve overshooting a real value."""
    if not points:
        return ""

    def slope(i):
        a, b = points[i - 1][1], points[i][1]
        if i == len(points) - 1:
            return (b - a) * 0.6
        c = points[i + 1][1]
        if (b - a) * (c - b) <= 0:
            return 0
        return 2 * (b - a) * (c - b) / (c - a)

    path = f"M{points[0][0]:.2f},{points[0][1]:.2f}"
    for i, ((x1, y1), (x2, y2)) in enumerate(zip(points, points[1:], strict=False)):
        d = (x2 - x1) / 3
        u = (slope(i) if i else (y2 - y1) * 0.6) / 3
        v = slope(i + 1) / 3
        path += f" C{x1 + d:.2f},{y1 + u:.2f} {x2 - d:.2f},{y2 - v:.2f} {x2:.2f},{y2:.2f}"
    return path


def axis_label(amount):
    if amount == 0:
        return "₹0"
    for divisor, suffix in ((1_000_000_000, "Cr"), (10_000_000, "L"), (100_000, "k")):
        if abs(amount) >= divisor and (amount * 100) % divisor == 0:
            return f"₹{amount / divisor:g}{suffix}"
    return inr(amount)


def scale(values):
    high = max(0, *values)
    low = min(0, *values)
    approx = max(1, (high - low) / 4)
    mag = 10 ** math.floor(math.log10(approx))
    step = next(
        math.ceil(x * mag)
        for x in (1, 1.25, 1.5, 2, 2.5, 3, 4, 5, 6, 7.5, 8, 10)
        if x * mag >= approx
    )
    start = math.floor(low / step) * step
    end = math.ceil(high / step) * step
    if end - start < 3 * step:
        end = start + 4 * step
    return list(range(start, end + step, step))


def movement(rows, weekly=False):
    if weekly:
        grouped = []
        for i in range(0, len(rows), 7):
            group = rows[i : i + 7]
            grouped.append(dict(totals(group), day=group[0]["day"], last=group[-1]["day"]))
        rows = grouped

    def fmt(day):
        return day.strftime("%d %b").lstrip("0")

    ticks = scale([r[k] for r in rows for k in ("advised", "cash")])

    def y(value):
        return round(200 * (ticks[-1] - value) / (ticks[-1] - ticks[0]), 2)

    def x(i):
        return round(i * 600 / (len(rows) - 1), 2) if len(rows) > 1 else 300

    marks = [
        {
            "title": fmt(row["day"]) + (f" – {fmt(row['last'])}" if "last" in row else ""),
            "label": fmt(row["day"]),
            "x": x(i),
            "cash": row["cash"],
            "advised": row["advised"],
            "a": y(row["advised"]),
            "b": y(row["cash"]),
        }
        for i, row in enumerate(rows)
    ]
    labels = (
        [
            marks[round(i * (len(rows) - 1) / min(len(rows) - 1, 5))]
            for i in range(min(len(rows), 6))
        ]
        if len(rows) > 1
        else marks
    )
    series = [curve([(m["x"], m[k]) for m in marks]) for k in ("a", "b")]
    return {
        "series": series,
        "marks": marks,
        "labels": labels,
        "zero": y(0),
        "ticks": [{"y": y(t), "label": axis_label(t)} for t in reversed(ticks)],
    }


def sparkline(values):
    if len(values) < 2 or max(values) == min(values):
        return ""
    lo, hi = min(values), max(values)
    return curve(
        [(i * 86 / (len(values) - 1), 29 - 26 * (v - lo) / (hi - lo)) for i, v in enumerate(values)]
    )


def ring(counts):
    start = 0
    data = []
    total = sum(counts)
    for label, kind, color, n in zip(
        ("Fully matched", "Partially matched", "Unmatched"),
        ("full", "partial", "none"),
        ("#059982", "#f4ae46", "#9daac0"),
        counts,
        strict=True,
    ):
        pct = n * 100 / total if total else 0
        # Reserve both endpoints for exact values, even for a single open line.
        rounded = round(pct, 1)
        percent = f"{rounded:g}"
        if 0 < n < total:
            if rounded == 100:
                percent = ">99.9"
            elif rounded == 0:
                percent = "<0.1"
        gap = min(0.8, pct * 0.25) if pct < 100 else 0
        data.append(
            {
                "name": label,
                "value": n,
                "key": kind,
                "color": color,
                "length": round(pct - gap, 3),
                "offset": -round(start + gap / 2, 3),
                "percent": percent,
            }
        )
        start += pct
    return data
