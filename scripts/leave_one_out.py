"""Necessity check: drop each chosen index in turn and measure what it costs.

The advisor claims the indexes it keeps pay for themselves. That claim is
checkable directly, so this script checks it: it measures the chosen set and
every set with one index removed, round robin, and reports what each index is
worth. An index whose removal makes the workload faster did not earn its place.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from idxpayoff.candidates import IndexCandidate  # noqa: E402
from idxpayoff.measure import Harness  # noqa: E402
from idxpayoff.workload import load_workload  # noqa: E402

DEFAULT_JSON = os.path.join(ROOT, "docs", "results.json")
DEFAULT_OUT = os.path.join(ROOT, "docs", "leave_one_out.json")


def parse_ddl(statements):
    out = []
    for sql in statements:
        m = re.search(r"ON\s+(\w+)\s*\((.*)\)\s*$", sql)
        if not m:
            raise ValueError("cannot parse %r" % sql)
        out.append(IndexCandidate(m.group(1), tuple(c.strip() for c in m.group(2).split(","))))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--results", default=DEFAULT_JSON)
    ap.add_argument("--workload", default=os.path.join(ROOT, "examples", "shop_workload.json"))
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--rounds", type=int, default=2)
    args = ap.parse_args()

    with open(args.results, "r", encoding="utf-8") as fh:
        results = json.load(fh)
    chosen = parse_ddl(results["ddl"])
    workload = load_workload(args.workload)
    db_path = results["db"]
    if not os.path.exists(db_path):
        db_path = os.path.join(ROOT, "examples", "shop.db")

    configs = {"all": list(chosen)}
    for cand in chosen:
        configs["without " + cand.label] = [c for c in chosen if c != cand]

    harness = Harness(db_path, workload, reps=3, verbose=True)
    try:
        print("measuring %d configurations over %d rounds" % (len(configs), args.rounds))
        measured = harness.measure_many(configs, rounds=args.rounds)
    finally:
        harness.clear()
        harness.close()

    base = measured["all"].weighted_cost(workload)
    rows = []
    for label, m in measured.items():
        if label == "all":
            continue
        total = m.weighted_cost(workload)
        rows.append(
            {
                "index": label.replace("without ", ""),
                "without_ms": total,
                "delta_ms": total - base,
                "delta_percent": 100.0 * (total - base) / base,
                "bytes_freed": measured["all"].index_bytes - m.index_bytes,
            }
        )
    rows.sort(key=lambda r: -r["delta_ms"])
    print()
    print("chosen set measures %.2f ms with %d indexes" % (base, len(chosen)))
    print("%-46s %11s %10s %9s" % ("index removed", "without ms", "delta ms", "delta %"))
    print("-" * 80)
    for row in rows:
        print(
            "%-46s %11.2f %10.2f %8.1f%%"
            % (row["index"], row["without_ms"], row["delta_ms"], row["delta_percent"])
        )
    unnecessary = [r for r in rows if r["delta_ms"] < 0]
    print()
    if unnecessary:
        print("%d index(es) did not earn their place:" % len(unnecessary))
        for row in unnecessary:
            print("  %s (removing it saves %.2f ms)" % (row["index"], -row["delta_ms"]))
    else:
        print("every chosen index earns its place: removing any one of them is slower")
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump({"base_ms": base, "rows": rows}, fh, indent=2)
    print("wrote %s" % args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
