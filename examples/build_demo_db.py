"""Generate the demo database: a small order management backend with no indexes.

The data is synthetic and fully seeded, so the whole demo is reproducible. Only
primary keys exist when this finishes, which is the state most SQLite databases
are actually in when someone first notices they are slow.
"""

from __future__ import annotations

import argparse
import os
import random
import sqlite3

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA_PATH = os.path.join(HERE, "shop_schema.sql")
DEFAULT_DB = os.path.join(HERE, "shop.db")

# Row counts at scale 1.0. Chosen so that a full table scan is clearly visible
# in the timings while the whole database still fits comfortably in page cache.
COUNTS = {
    "regions": 12,
    "categories": 40,
    "brands": 120,
    "customers": 30_000,
    "products": 6_000,
    "orders": 120_000,
    "order_items": 300_000,
    "events": 200_000,
}


def build(db_path: str = DEFAULT_DB, scale: float = 1.0, seed: int = 7) -> str:
    if os.path.exists(db_path):
        os.remove(db_path)
    for suffix in ("-wal", "-shm"):
        if os.path.exists(db_path + suffix):
            os.remove(db_path + suffix)

    n = {table: max(1, int(count * scale)) for table, count in COUNTS.items()}
    rng = random.Random(seed)
    conn = sqlite3.connect(db_path)
    with open(SCHEMA_PATH, "r", encoding="utf-8") as fh:
        conn.executescript(fh.read())

    conn.executemany(
        "INSERT INTO regions VALUES(?,?)",
        [(i, "region-%02d" % i) for i in range(n["regions"])],
    )
    conn.executemany(
        "INSERT INTO categories VALUES(?,?)",
        [(i, "category-%02d" % i) for i in range(n["categories"])],
    )
    conn.executemany(
        "INSERT INTO brands VALUES(?,?)",
        [(i, "brand-%03d" % i) for i in range(n["brands"])],
    )
    conn.executemany(
        "INSERT INTO customers VALUES(?,?,?,?,?)",
        [
            (
                i,
                rng.randrange(n["regions"]),
                rng.randrange(4),
                1_600_000_000 + rng.randrange(60_000_000),
                "customer%06d@example.invalid" % i,
            )
            for i in range(n["customers"])
        ],
    )
    conn.executemany(
        "INSERT INTO products VALUES(?,?,?,?,?)",
        [
            (
                i,
                rng.randrange(n["categories"]),
                rng.randrange(n["brands"]),
                rng.randrange(100, 50_000),
                "product-%05d" % i,
            )
            for i in range(n["products"])
        ],
    )
    # status is a deterministic function of the row id so that the demo's UPDATE
    # batch can be undone exactly, which keeps repeated write timings comparable.
    conn.executemany(
        "INSERT INTO orders VALUES(?,?,?,?,?)",
        [
            (
                i,
                rng.randrange(n["customers"]),
                1_660_000_000 + rng.randrange(40_000_000),
                (i * 7919) % 5,
                rng.randrange(500, 200_000),
            )
            for i in range(n["orders"])
        ],
    )
    conn.executemany(
        "INSERT INTO order_items VALUES(?,?,?,?,?)",
        [
            (
                i,
                rng.randrange(n["orders"]),
                rng.randrange(n["products"]),
                1 + rng.randrange(5),
                rng.randrange(100, 50_000),
            )
            for i in range(n["order_items"])
        ],
    )
    conn.executemany(
        "INSERT INTO events VALUES(?,?,?,?)",
        [
            (
                i,
                rng.randrange(n["customers"]),
                rng.randrange(8),
                1_660_000_000 + rng.randrange(40_000_000),
            )
            for i in range(n["events"])
        ],
    )
    conn.commit()
    conn.execute("ANALYZE")
    conn.commit()
    conn.close()
    return db_path


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--scale", type=float, default=1.0, help="multiply every row count")
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()
    path = build(args.db, scale=args.scale, seed=args.seed)
    print("built %s (%.2f MB)" % (path, os.path.getsize(path) / 1e6))
    for table, count in COUNTS.items():
        print("  %-12s %8d rows" % (table, max(1, int(count * args.scale))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
