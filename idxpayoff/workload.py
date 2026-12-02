"""Workload specification: read statements, write batches and their relative weights."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import List, Optional


@dataclass
class ReadStatement:
    """A SELECT executed `weight` times per workload unit."""

    id: str
    sql: str
    weight: float = 1.0


@dataclass
class WriteStatement:
    """A write batch executed `weight` times per workload unit.

    `undo` must restore the table contents exactly, because the measurement
    harness replays the batch many times against the same database.
    """

    id: str
    sql: str
    undo: str
    weight: float = 1.0


@dataclass
class Workload:
    name: str
    reads: List[ReadStatement] = field(default_factory=list)
    writes: List[WriteStatement] = field(default_factory=list)
    extra_candidates: List[str] = field(default_factory=list)

    @property
    def read_weight_total(self) -> float:
        return sum(r.weight for r in self.reads)

    @property
    def write_weight_total(self) -> float:
        return sum(w.weight for w in self.writes)

    def scaled(self, write_scale: float) -> "Workload":
        """Return a copy whose write weights are multiplied by `write_scale`."""
        return Workload(
            name=self.name,
            reads=list(self.reads),
            writes=[WriteStatement(w.id, w.sql, w.undo, w.weight * write_scale) for w in self.writes],
            extra_candidates=list(self.extra_candidates),
        )


def _require(obj: dict, key: str, where: str):
    if key not in obj:
        raise ValueError("workload %s is missing required key %r" % (where, key))
    return obj[key]


def load_workload(path: str) -> Workload:
    with open(path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    reads = []
    for i, r in enumerate(raw.get("reads", [])):
        where = "reads[%d]" % i
        reads.append(
            ReadStatement(
                id=str(_require(r, "id", where)),
                sql=str(_require(r, "sql", where)).strip(),
                weight=float(r.get("weight", 1.0)),
            )
        )
    writes = []
    for i, w in enumerate(raw.get("writes", [])):
        where = "writes[%d]" % i
        writes.append(
            WriteStatement(
                id=str(_require(w, "id", where)),
                sql=str(_require(w, "sql", where)).strip(),
                undo=str(_require(w, "undo", where)).strip(),
                weight=float(w.get("weight", 1.0)),
            )
        )
    if not reads:
        raise ValueError("workload needs at least one read statement")
    ids = [r.id for r in reads] + [w.id for w in writes]
    if len(set(ids)) != len(ids):
        raise ValueError("statement ids must be unique")
    return Workload(
        name=str(raw.get("name", "workload")),
        reads=reads,
        writes=writes,
        extra_candidates=[str(s) for s in raw.get("extra_candidates", [])],
    )


def parse_size(text: str) -> Optional[int]:
    """Parse a byte budget such as '8MB', '512kb', '1.5 MiB' or a raw integer."""
    if text is None:
        return None
    s = str(text).strip().lower().replace(" ", "")
    if s in ("none", "inf", "unlimited"):
        return None
    units = (("kib", 1024), ("mib", 1024 ** 2), ("gib", 1024 ** 3),
             ("kb", 1000), ("mb", 1000 ** 2), ("gb", 1000 ** 3),
             ("k", 1000), ("m", 1000 ** 2), ("g", 1000 ** 3), ("b", 1))
    for suffix, mult in units:
        if s.endswith(suffix):
            return int(float(s[: -len(suffix)]) * mult)
    return int(float(s))
