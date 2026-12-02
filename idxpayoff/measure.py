"""Measurement harness: materialize an index configuration and time the workload.

Every number this project reports comes from here. SQLite has no hypothetical
index facility, so the harness does the only thing that is actually sound in an
embedded engine: it creates the indexes, runs ANALYZE so the planner sees fresh
statistics, executes the real statements, and takes the minimum of several
repetitions. Configurations are evaluated round robin when they are compared,
because this machine drifts over minutes and a sequential sweep would turn that
drift into a fake result.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .candidates import IndexCandidate
from .workload import Workload

MANAGED_PREFIX = "idxpayoff_"
PAGE_SIZE_FALLBACK = 4096


@dataclass
class Measurement:
    """Timings for one materialized index configuration."""

    index_names: Tuple[str, ...]
    index_bytes: int
    read_ms: Dict[str, float] = field(default_factory=dict)
    write_ms: Dict[str, float] = field(default_factory=dict)

    def weighted_cost(self, workload: Workload) -> float:
        """Milliseconds for one pass of the weighted workload."""
        return self.read_cost(workload) + self.write_cost(workload)

    def read_cost(self, workload: Workload) -> float:
        return sum(r.weight * self.read_ms[r.id] for r in workload.reads if r.id in self.read_ms)

    def write_cost(self, workload: Workload) -> float:
        return sum(w.weight * self.write_ms[w.id] for w in workload.writes if w.id in self.write_ms)


class Harness:
    def __init__(self, db_path: str, workload: Workload, reps: int = 3, verbose: bool = True):
        self.db_path = db_path
        self.workload = workload
        self.reps = reps
        self.verbose = verbose
        self.conn = sqlite3.connect(db_path)
        self.journal_mode = str(
            self.conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        ).lower()
        self.page_size = self.conn.execute("PRAGMA page_size").fetchone()[0] or PAGE_SIZE_FALLBACK
        self.index_builds = 0
        self.statements_timed = 0
        self.empty_bytes: Optional[int] = None
        self._cache: Dict[frozenset, Measurement] = {}

    def close(self) -> None:
        self.conn.close()

    def _log(self, msg: str) -> None:
        if self.verbose:
            print(msg, flush=True)

    def used_bytes(self) -> int:
        """Bytes of live pages, excluding the freelist, so drops do not inflate it."""
        pages = self.conn.execute("PRAGMA page_count").fetchone()[0]
        free = self.conn.execute("PRAGMA freelist_count").fetchone()[0]
        return (pages - free) * self.page_size

    def managed_indexes(self) -> List[str]:
        rows = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE ?",
            (MANAGED_PREFIX + "%",),
        ).fetchall()
        return [r[0] for r in rows]

    def clear(self) -> None:
        for name in self.managed_indexes():
            self.conn.execute("DROP INDEX %s" % name)
        self.conn.commit()

    def apply(self, cands: Sequence[IndexCandidate]) -> int:
        """Make the managed index set exactly `cands`, returning its size in bytes.

        Only the difference against the live set is built, which matters during
        refinement where consecutive configurations differ by one index. Size is
        measured against the recorded no index page count, so it stays an actual
        measurement rather than a sum of estimates.
        """
        target = {c.name: c for c in cands}
        live = set(self.managed_indexes())
        for name in sorted(live - set(target)):
            self.conn.execute("DROP INDEX %s" % name)
        self.conn.commit()
        if not (live & set(target)):
            # The managed set passed through empty, so this is a free chance to
            # refresh the no index page count that every size measurement is
            # taken against. Write batches leave partially filled table pages
            # behind, and a stale baseline would quietly inflate index sizes.
            self.empty_bytes = self.used_bytes()
        for name in sorted(set(target) - live):
            self.conn.execute(target[name].ddl)
            self.index_builds += 1
        self.conn.commit()
        if not target:
            self.empty_bytes = self.used_bytes()
            size = 0
        elif self.empty_bytes is not None:
            size = self.used_bytes() - self.empty_bytes
        else:
            for name in sorted(target):
                self.conn.execute("DROP INDEX %s" % name)
            self.conn.commit()
            self.empty_bytes = self.used_bytes()
            for name in sorted(target):
                self.conn.execute(target[name].ddl)
                self.index_builds += 1
            self.conn.commit()
            size = self.used_bytes() - self.empty_bytes
        self.conn.execute("ANALYZE")
        self.conn.commit()
        return max(size, 0)

    def _time_once(self, sql: str) -> float:
        start = time.perf_counter()
        self.conn.execute(sql).fetchall()
        return (time.perf_counter() - start) * 1000.0

    def time_reads(self) -> Dict[str, float]:
        out = {}
        for stmt in self.workload.reads:
            best = float("inf")
            for _ in range(self.reps):
                best = min(best, self._time_once(stmt.sql))
                self.statements_timed += 1
            out[stmt.id] = best
        return out

    def _checkpoint(self) -> None:
        if self.journal_mode == "wal":
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def time_writes(self) -> Dict[str, float]:
        """Time each write batch including the checkpoint of its own dirty pages.

        Index maintenance is not finished when the transaction commits: the
        pages it dirtied still have to reach the database file. Leaving that out
        of the timed region does not make it free, it just charges it to whoever
        measures next, and that is decided by measurement order rather than by
        the index set. So each batch starts from a truncated write ahead log and
        pays for its own write back, which makes the number both complete and
        repeatable to about one percent.
        """
        out = {}
        for stmt in self.workload.writes:
            best = float("inf")
            for _ in range(max(self.reps - 1, 1)):
                start = time.perf_counter()
                self.conn.execute(stmt.sql)
                self.conn.commit()
                self._checkpoint()
                best = min(best, (time.perf_counter() - start) * 1000.0)
                self.statements_timed += 1
                self.conn.execute(stmt.undo)
                self.conn.commit()
                self._checkpoint()
            out[stmt.id] = best
        return out

    def warmup(self) -> None:
        """Run every statement once untimed.

        The first execution against a freshly built index set pays for cold
        pages and for growing the write ahead log. Without this the measurement
        right after a CREATE INDEX reads as much as twice the steady state cost,
        which is enough to make the refinement loop accept the wrong set.
        """
        for stmt in self.workload.reads:
            self.conn.execute(stmt.sql).fetchall()
        for stmt in self.workload.writes:
            self.conn.execute(stmt.sql)
            self.conn.commit()
            self.conn.execute(stmt.undo)
            self.conn.commit()
        self._checkpoint()

    def measure(
        self, cands: Sequence[IndexCandidate], use_cache: bool = True, passes: int = 1
    ) -> Measurement:
        key = frozenset(c.name for c in cands)
        if use_cache and key in self._cache:
            return self._cache[key]
        size = self.apply(cands)
        self.warmup()
        read_ms = self.time_reads()
        write_ms = self.time_writes()
        for _ in range(max(0, passes - 1)):
            again_read = self.time_reads()
            again_write = self.time_writes()
            read_ms = {k: min(v, again_read[k]) for k, v in read_ms.items()}
            write_ms = {k: min(v, again_write[k]) for k, v in write_ms.items()}
        m = Measurement(
            index_names=tuple(sorted(c.name for c in cands)),
            index_bytes=size,
            read_ms=read_ms,
            write_ms=write_ms,
        )
        self._cache[key] = m
        return m

    def measure_many(
        self, configs: Dict[str, Sequence[IndexCandidate]], rounds: int = 3
    ) -> Dict[str, Measurement]:
        """Measure several configurations round robin and keep the per statement minimum."""
        best: Dict[str, Measurement] = {}
        for rnd in range(rounds):
            for label, cands in configs.items():
                m = self.measure(cands, use_cache=False)
                if label not in best:
                    best[label] = m
                else:
                    prev = best[label]
                    best[label] = Measurement(
                        index_names=m.index_names,
                        index_bytes=m.index_bytes,
                        read_ms={k: min(v, prev.read_ms[k]) for k, v in m.read_ms.items()},
                        write_ms={k: min(v, prev.write_ms[k]) for k, v in m.write_ms.items()},
                    )
            self._log(
                "  round %d/%d: %s"
                % (
                    rnd + 1,
                    rounds,
                    "  ".join(
                        "%s=%.1f ms" % (label, best[label].weighted_cost(self.workload))
                        for label in configs
                    ),
                )
            )
        return best

    def profile_singletons(
        self, cands: Sequence[IndexCandidate]
    ) -> Tuple[Measurement, Dict[str, Measurement], Dict[str, int]]:
        """Measure the empty configuration and then each candidate on its own.

        Returns the baseline measurement, the per candidate measurements, and the
        per candidate index size in bytes. This is the only pass whose cost grows
        with the candidate count, and it is linear: one index build each.
        """
        self._log("baseline (no managed indexes)")
        baseline = self.measure([])
        singles: Dict[str, Measurement] = {}
        sizes: Dict[str, int] = {}
        for i, cand in enumerate(cands):
            m = self.measure([cand], use_cache=False)
            singles[cand.name] = m
            sizes[cand.name] = m.index_bytes
            read_delta = m.read_cost(self.workload) - baseline.read_cost(self.workload)
            write_delta = m.write_cost(self.workload) - baseline.write_cost(self.workload)
            self._log(
                "  [%2d/%2d] %-42s %8.1f KB  read %+9.2f ms  write %+8.2f ms"
                % (i + 1, len(cands), cand.label, m.index_bytes / 1024.0, read_delta, write_delta)
            )
        return baseline, singles, sizes

    def drift_check(self) -> Tuple[float, float]:
        """Re-measure the empty configuration to quantify machine drift."""
        first = self._cache.get(frozenset())
        again = self.measure([], use_cache=False)
        cost = again.weighted_cost(self.workload)
        if first is None:
            return cost, cost
        return first.weighted_cost(self.workload), cost


def candidates_by_name(cands: Iterable[IndexCandidate]) -> Dict[str, IndexCandidate]:
    return {c.name: c for c in cands}
