"""Command line entry point: python -m idxpayoff --db shop.db --workload w.json"""

from __future__ import annotations

import argparse

from .advisor import advise
from .report import text_report, write_json
from .workload import load_workload


def main() -> int:
    ap = argparse.ArgumentParser(prog="idxpayoff", description=__doc__)
    ap.add_argument("--db", required=True, help="path to the SQLite database to tune")
    ap.add_argument("--workload", required=True, help="path to the workload JSON file")
    ap.add_argument("--budget", default=None,
                    help="index space budget, for example 8MB or 40%% (default: unbounded)")
    ap.add_argument("--max-candidates", type=int, default=48)
    ap.add_argument("--reps", type=int, default=3, help="timed repetitions per statement")
    ap.add_argument("--verify-rounds", type=int, default=3,
                    help="round robin passes over the compared configurations")
    ap.add_argument("--max-evaluations", type=int, default=10,
                    help="measured configurations the refinement loop may try")
    ap.add_argument("--json", default=None, help="write the full result artifact here")
    ap.add_argument("--apply", action="store_true",
                    help="leave the chosen indexes in place instead of dropping them")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    workload = load_workload(args.workload)
    result = advise(
        args.db,
        workload,
        budget=args.budget,
        max_candidates=args.max_candidates,
        reps=args.reps,
        verify_rounds=args.verify_rounds,
        max_evaluations=args.max_evaluations,
        verbose=not args.quiet,
    )
    print()
    print(text_report(result))
    if args.json:
        write_json(result, args.json)
        print()
        print("wrote %s" % args.json)
    if args.apply:
        import sqlite3

        conn = sqlite3.connect(args.db)
        for ddl in result.ddl():
            conn.execute(ddl)
        conn.execute("ANALYZE")
        conn.commit()
        conn.close()
        print("applied %d indexes to %s" % (len(result.ddl()), args.db))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
