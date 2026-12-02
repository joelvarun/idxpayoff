"""Render docs/before_after.png from the measured results written by run_demo.py.

Three panels, because the result has three different jobs to do: a headline
number, a like for like comparison of the configurations a developer would
actually reach for, and the measured frontier behind the recommendation.
"""

from __future__ import annotations

import argparse
import json
import os

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.gridspec import GridSpec  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DEFAULT_JSON = os.path.join(ROOT, "docs", "results.json")
DEFAULT_PNG = os.path.join(ROOT, "docs", "before_after.png")

SURFACE = "#fcfcfb"
INK = "#0b0b0b"
INK_2 = "#52514e"
MUTED = "#898781"
GRID = "#e1e0d9"
SERIES_1 = "#2a78d6"
SERIES_2 = "#eb6834"

BAR_ORDER = ["index-everything", "ratio-greedy", "idxpayoff"]
BAR_TITLES = {
    "no-indexes": "no indexes",
    "index-everything": "index everything",
    "ratio-greedy": "ratio greedy",
    "milp-seed": "MILP seed",
    "idxpayoff": "idxpayoff",
}


def style_axes(ax, ylabel: str = "") -> None:
    ax.set_facecolor(SURFACE)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(GRID)
        ax.spines[side].set_linewidth(1.0)
    ax.tick_params(colors=MUTED, labelsize=9, length=0)
    ax.grid(axis="y", color=GRID, linewidth=1.0, alpha=0.9, linestyle="-")
    ax.set_axisbelow(True)
    if ylabel:
        ax.set_ylabel(ylabel, color=INK_2, fontsize=9.5)


def hero_panel(ax, data) -> None:
    configs = data["configs"]
    untuned = configs["no-indexes"]["total_ms"]
    tuned = configs["idxpayoff"]["total_ms"]
    everything = configs["index-everything"]
    ax.set_facecolor(SURFACE)
    ax.axis("off")
    ax.text(0, 0.92, "measured workload time", color=INK_2, fontsize=10.5, va="top")
    ax.text(0, 0.78, "%.0fx faster" % (untuned / tuned), color=INK, fontsize=34,
            fontweight="bold", va="top")
    ax.text(0, 0.565, "than the untuned database", color=INK_2, fontsize=10.5, va="top")
    rows = [
        ("untuned, primary keys only", "%.0f ms" % untuned),
        ("index everything (%.1f MB)" % (everything["index_bytes"] / 1e6),
         "%.1f ms" % everything["total_ms"]),
        ("idxpayoff (%.1f MB)" % (configs["idxpayoff"]["index_bytes"] / 1e6), "%.1f ms" % tuned),
    ]
    y = 0.41
    for label, value in rows:
        ax.text(0, y, label, color=INK_2, fontsize=9.5, va="center")
        ax.text(1.0, y, value, color=INK, fontsize=9.5, va="center", ha="right")
        y -= 0.115
    ax.text(0, y - 0.02,
            "%d of %d candidate indexes kept, %.1fx less index\nspace than indexing everything"
            % (configs["idxpayoff"]["indexes"], len(data["candidates"]),
               everything["index_bytes"] / max(configs["idxpayoff"]["index_bytes"], 1)),
            color=MUTED, fontsize=8.5, va="top")
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)


def bar_panel(ax, data) -> None:
    configs = data["configs"]
    labels = [key for key in BAR_ORDER if key in configs]
    reads = [configs[key]["read_ms"] for key in labels]
    writes = [configs[key]["write_ms"] for key in labels]
    x = list(range(len(labels)))
    style_axes(ax, "ms of database time per workload unit")
    ax.bar(x, reads, width=0.5, color=SERIES_1, label="read statements",
           edgecolor=SURFACE, linewidth=1.5)
    ax.bar(x, writes, width=0.5, bottom=reads, color=SERIES_2,
           label="write amplification", edgecolor=SURFACE, linewidth=1.5)
    top = max(r + w for r, w in zip(reads, writes))
    for i, key in enumerate(labels):
        total = configs[key]["total_ms"]
        ax.text(i, total + top * 0.03, "%.1f ms" % total, ha="center", color=INK,
                fontsize=10.5, fontweight="bold")
    ax.set_xticks(x)
    ax.set_xticklabels(
        [
            "%s\n%d indexes, %.1f MB"
            % (BAR_TITLES.get(key, key), configs[key]["indexes"], configs[key]["index_bytes"] / 1e6)
            for key in labels
        ],
        color=INK_2,
        fontsize=10,
    )
    ax.set_ylim(0, top * 1.18)
    legend = ax.legend(frameon=False, loc="upper right", fontsize=9)
    for text in legend.get_texts():
        text.set_color(INK_2)
    ax.set_title("where the time goes, same workload, same database",
                 color=INK, fontsize=11, loc="left", pad=10)


def frontier_panel(ax, data) -> None:
    style_axes(ax, "measured workload time, ms (log scale)")
    points = data.get("frontier", [])
    for method, label, color in (
        ("exact", "exact MILP choice", SERIES_1),
        ("greedy", "ratio greedy choice", SERIES_2),
    ):
        pts = sorted(
            (p["index_bytes"] / 1e6, p["measured_ms"]) for p in points if p["method"] == method
        )
        if not pts:
            continue
        ax.plot([p[0] for p in pts], [p[1] for p in pts], color=color, linewidth=2.0,
                linestyle="-", marker="o", markersize=8, markerfacecolor=color,
                markeredgecolor=SURFACE, markeredgewidth=1.5, label=label)
    everything = data["configs"]["index-everything"]
    ax.scatter([everything["index_bytes"] / 1e6], [everything["total_ms"]], s=90, marker="s",
               color=MUTED, edgecolor=SURFACE, linewidth=1.5, zorder=5, label="index everything")
    ax.annotate("index everything", (everything["index_bytes"] / 1e6, everything["total_ms"]),
                textcoords="offset points", xytext=(-8, 11), ha="right", color=INK_2, fontsize=9)
    exact_points = [p for p in points if p["method"] == "exact"]
    if exact_points:
        best = min(exact_points, key=lambda p: p["measured_ms"])
        ax.annotate("best measured point, %.1f ms at %.1f MB"
                    % (best["measured_ms"], best["index_bytes"] / 1e6),
                    (best["index_bytes"] / 1e6, best["measured_ms"]),
                    textcoords="offset points", xytext=(14, 4), color=INK, fontsize=9)
    ax.set_yscale("log")
    lo = min(p["measured_ms"] for p in points) if points else 1.0
    hi = max([p["measured_ms"] for p in points] + [everything["total_ms"]]) if points else 10.0
    ticks = [t for t in (50, 75, 100, 150, 200, 300, 500, 750, 1000, 1500) if lo * 0.8 <= t <= hi * 1.25]
    if ticks:
        ax.set_yticks(ticks)
        ax.set_yticklabels(["%d" % t for t in ticks])
    ax.minorticks_off()
    ax.set_xlabel("index space, MB", color=INK_2, fontsize=9.5)
    legend = ax.legend(frameon=False, loc="upper right", fontsize=9)
    for text in legend.get_texts():
        text.set_color(INK_2)
    ax.set_title("the measured budget frontier: more index space is not monotonically better",
                 color=INK, fontsize=11, loc="left", pad=10)


def render(json_path: str, png_path: str) -> str:
    with open(json_path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    plt.rcParams["font.family"] = ["Segoe UI", "DejaVu Sans"]
    fig = plt.figure(figsize=(12.0, 8.6), facecolor=SURFACE)
    grid = GridSpec(2, 2, figure=fig, width_ratios=[1.0, 1.5], height_ratios=[1.0, 1.0],
                    hspace=0.40, wspace=0.22, left=0.07, right=0.97, top=0.86, bottom=0.08)
    fig.suptitle("idxpayoff: indexes that pay for themselves", x=0.07, y=0.965, ha="left",
                 color=INK, fontsize=15, fontweight="bold")
    fig.text(0.07, 0.915,
             "SQLite demo database %s, %d read statements and %d write batches per workload unit, "
             "every number measured on one machine"
             % (os.path.basename(data["db"]), len(data["workload"]["reads"]),
                len(data["workload"]["writes"])),
             ha="left", color=INK_2, fontsize=10)
    hero_panel(fig.add_subplot(grid[0, 0]), data)
    bar_panel(fig.add_subplot(grid[0, 1]), data)
    frontier_panel(fig.add_subplot(grid[1, :]), data)
    os.makedirs(os.path.dirname(png_path), exist_ok=True)
    fig.savefig(png_path, dpi=140, facecolor=SURFACE)
    plt.close(fig)
    return png_path


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--json", default=DEFAULT_JSON)
    ap.add_argument("--out", default=DEFAULT_PNG)
    args = ap.parse_args()
    path = render(args.json, args.out)
    print("wrote %s (%.1f KB)" % (path, os.path.getsize(path) / 1024.0))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
