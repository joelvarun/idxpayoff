"""End to end demo: build the database, tune it, write the result artifact.

Everything printed here is measured on the machine that runs it. Expect a few
minutes: the candidate profile builds one index per candidate, and the frontier
sweep materializes two index sets per budget point.
"""

from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "examples"))

import build_demo_db  # noqa: E402

from idxpayoff.advisor import advise  # noqa: E402
from idxpayoff.report import text_report, write_json  # noqa: E402
from idxpayoff.workload import load_workload  # noqa: E402

DEFAULT_DB = os.path.join(ROOT, "examples", "shop.db")
DEFAULT_WORKLOAD = os.path.join(ROOT, "examples", "shop_workload.json")
DEFAULT_JSON = os.path.join(ROOT, "docs", "results.json")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--workload", default=DEFAULT_WORKLOAD)
    ap.add_argument("--json", default=DEFAULT_JSON)
    ap.add_argument("--budget", default=None,
                    help="index space budget for the headline run, for example 8MB or 40%% "
                         "(default: unbounded, so the optimizer keeps only indexes that pay for themselves)")
    ap.add_argument("--scale", type=float, default=1.0, help="demo database size multiplier")
    ap.add_argument("--max-candidates", type=int, default=32)
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--verify-rounds", type=int, default=3)
    ap.add_argument("--max-evaluations", type=int, default=14)
    ap.add_argument("--keep-db", action="store_true", help="reuse an existing demo database")
    args = ap.parse_args()

    if args.keep_db and os.path.exists(args.db):
        print("reusing %s (%.2f MB)" % (args.db, os.path.getsize(args.db) / 1e6))
    else:
        print("building the demo database")
        build_demo_db.build(args.db, scale=args.scale)
        print("  %s (%.2f MB)" % (args.db, os.path.getsize(args.db) / 1e6))

    workload = load_workload(args.workload)
    result = advise(
        args.db,
        workload,
        budget=args.budget,
        max_candidates=args.max_candidates,
        reps=args.reps,
        verify_rounds=args.verify_rounds,
        max_evaluations=args.max_evaluations,
        sensitivity_scales=(0.0, 0.25, 0.5, 1.0, 2.0, 4.0),
        pareto_fractions=(0.1, 0.2, 0.3, 0.5, 0.75, 1.0),
        verbose=True,
    )
    print()
    print(text_report(result))
    os.makedirs(os.path.dirname(args.json), exist_ok=True)
    write_json(result, args.json)
    print()
    print("wrote %s" % args.json)
    print("next: python scripts/make_chart.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
