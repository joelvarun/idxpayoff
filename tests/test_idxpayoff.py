"""Tests. Run with `python -m pytest tests` or `python tests/test_idxpayoff.py`.

The important one is test_milp_matches_brute_force: the MILP formulation is the
part of this project that is supposed to be exact, so it is checked against
exhaustive enumeration on random models rather than trusted.
"""

from __future__ import annotations

import itertools
import os
import random
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from idxpayoff.candidates import IndexCandidate, enumerate_candidates, read_schema
from idxpayoff.measure import Harness
from idxpayoff.solve import CostModel, greedy_ratio, solve_exact, surrogate_cost
from idxpayoff.workload import ReadStatement, Workload, WriteStatement, parse_size

SCHEMA = """
CREATE TABLE person(id INTEGER PRIMARY KEY, team_id INT, age INT, email TEXT);
CREATE TABLE team(id INTEGER PRIMARY KEY, region TEXT);
"""


def _tiny_db(path: str, rows: int = 2000) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.executemany(
        "INSERT INTO person VALUES(?,?,?,?)",
        [(i, i % 17, 18 + (i % 50), "p%d@example.invalid" % i) for i in range(rows)],
    )
    conn.executemany("INSERT INTO team VALUES(?,?)", [(i, "r%d" % (i % 3)) for i in range(17)])
    conn.commit()
    conn.close()


def _workload() -> Workload:
    return Workload(
        name="tiny",
        reads=[
            ReadStatement("by_team", "SELECT id FROM person WHERE team_id = 3", 10),
            ReadStatement("by_email", "SELECT id FROM person WHERE email = 'p7@example.invalid'", 5),
            ReadStatement(
                "joined",
                "SELECT p.id FROM person p JOIN team t ON t.id = p.team_id WHERE t.region = 'r1'",
                2,
            ),
        ],
        writes=[
            WriteStatement(
                "insert_people",
                "WITH RECURSIVE s(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM s WHERE i < 50) "
                "INSERT INTO person(id, team_id, age, email) "
                "SELECT 900000 + i, i % 17, 30, 'tmp' FROM s",
                "DELETE FROM person WHERE id >= 900000",
                1,
            )
        ],
    )


def test_parse_size() -> None:
    assert parse_size("8MB") == 8_000_000
    assert parse_size("1.5 MiB") == 1_572_864
    assert parse_size("512kb") == 512_000
    assert parse_size("4096") == 4096
    assert parse_size("none") is None


def test_candidate_enumeration_uses_schema_and_roles() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "tiny.db")
        _tiny_db(path)
        conn = sqlite3.connect(path)
        schema = read_schema(conn)
        assert set(schema) == {"person", "team"}
        labels = {c.label for c in enumerate_candidates(conn, _workload(), max_candidates=40)}
        conn.close()
    assert "person(team_id)" in labels
    assert "person(email)" in labels
    assert "team(region)" in labels
    # id is an INTEGER PRIMARY KEY, so it is the rowid and indexing it is pointless.
    assert not any(c.startswith("person(id") or c.startswith("team(id") for c in labels)


def _random_model(rng: random.Random, n_cands: int, n_reads: int) -> CostModel:
    cands = [IndexCandidate("t", ("c%d" % i,)) for i in range(n_cands)]
    reads = [
        ReadStatement("q%d" % q, "SELECT 1", rng.choice([1.0, 3.0, 10.0])) for q in range(n_reads)
    ]
    writes = [WriteStatement("w", "SELECT 1", "SELECT 1", 1.0)]
    workload = Workload(name="rnd", reads=reads, writes=writes)
    base_read = {r.id: rng.uniform(5.0, 50.0) for r in reads}
    read_with = {}
    for cand in cands:
        row = {}
        for r in reads:
            row[r.id] = base_read[r.id] * (rng.uniform(0.02, 0.9) if rng.random() < 0.6 else 1.0)
        read_with[cand.name] = row
    return CostModel(
        workload=workload,
        candidates=cands,
        base_read=base_read,
        base_write={"w": 2.0},
        read_with=read_with,
        write_overhead={c.name: rng.uniform(0.1, 6.0) for c in cands},
        sizes={c.name: rng.randrange(1000, 9000) for c in cands},
    )


def test_milp_matches_brute_force() -> None:
    rng = random.Random(11)
    for trial in range(6):
        model = _random_model(rng, n_cands=8, n_reads=5)
        budget = int(sum(model.sizes.values()) * rng.choice([0.3, 0.6, 1.0]))
        names = [c.name for c in model.candidates]
        best_cost = float("inf")
        for size in range(len(names) + 1):
            for subset in itertools.combinations(names, size):
                if sum(model.sizes[n] for n in subset) > budget:
                    continue
                best_cost = min(best_cost, surrogate_cost(model, list(subset)))
        res = solve_exact(model, budget_bytes=budget)
        assert res.gap_percent < 1e-6, "trial %d left a gap: %r" % (trial, res.gap_percent)
        assert abs(res.objective - best_cost) < 1e-6, "trial %d: MILP %.6f, brute force %.6f" % (
            trial,
            res.objective,
            best_cost,
        )
        assert sum(model.sizes[n] for n in res.chosen) <= budget
        assert surrogate_cost(model, res.chosen) >= best_cost - 1e-6


def test_greedy_never_beats_the_exact_optimum() -> None:
    rng = random.Random(5)
    for _ in range(5):
        model = _random_model(rng, n_cands=10, n_reads=6)
        budget = int(sum(model.sizes.values()) * 0.5)
        exact = solve_exact(model, budget_bytes=budget)
        greedy = greedy_ratio(model, budget_bytes=budget)
        assert surrogate_cost(model, greedy) >= exact.objective - 1e-6
        assert sum(model.sizes[n] for n in greedy) <= budget


def test_harness_measures_and_restores() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "tiny.db")
        _tiny_db(path)
        workload = _workload()
        harness = Harness(path, workload, reps=1, verbose=False)
        try:
            rows_before = harness.conn.execute("SELECT count(*) FROM person").fetchone()[0]
            empty = harness.measure([])
            assert empty.index_bytes == 0
            assert set(empty.read_ms) == {r.id for r in workload.reads}
            cand = IndexCandidate("person", ("team_id",))
            with_index = harness.measure([cand])
            assert with_index.index_bytes > 0
            assert harness.managed_indexes() == [cand.name]
            # The write batch must leave the table exactly as it was found.
            rows_after = harness.conn.execute("SELECT count(*) FROM person").fetchone()[0]
            assert rows_before == rows_after
            harness.clear()
            assert harness.managed_indexes() == []
        finally:
            harness.close()


def main() -> int:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    failures = 0
    for test in tests:
        try:
            test()
            print("PASS %s" % test.__name__)
        except AssertionError as exc:
            failures += 1
            print("FAIL %s: %s" % (test.__name__, exc))
    print("%d passed, %d failed" % (len(tests) - failures, failures))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
