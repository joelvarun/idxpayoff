"""The optimization layer: an exact MILP over the measured cost model.

The model is explicit about what it assumes:

  read cost of statement q under index set S
      = min over s in S of the measured time of q with s alone
        (and the measured no index time if nothing helps)

  write cost of statement w under S
      = measured no index time plus the sum of the measured per index overheads

Both are first order approximations of a system with real index interaction, so
`advisor.py` materializes whatever this layer proposes and measures it for real.
What this layer does give is the exact optimum of that model: HiGHS, reached
through scipy.optimize.milp, returns a dual bound alongside the solution, so the
reported optimality gap is a number rather than a hope.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, List, Optional, Sequence, Tuple

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp

from .candidates import IndexCandidate
from .measure import Measurement
from .workload import Workload


@dataclass
class CostModel:
    """Per candidate measurements, folded into the coefficients the MILP needs."""

    workload: Workload
    candidates: List[IndexCandidate]
    base_read: Dict[str, float]
    base_write: Dict[str, float]
    read_with: Dict[str, Dict[str, float]]
    write_overhead: Dict[str, float]
    sizes: Dict[str, int]

    @property
    def base_read_cost(self) -> float:
        return sum(r.weight * self.base_read[r.id] for r in self.workload.reads)

    @property
    def base_write_cost(self) -> float:
        return sum(w.weight * self.base_write[w.id] for w in self.workload.writes)

    def by_name(self, name: str) -> IndexCandidate:
        for cand in self.candidates:
            if cand.name == name:
                return cand
        raise KeyError(name)

    def total_bytes(self) -> int:
        return sum(self.sizes[c.name] for c in self.candidates)


def build_cost_model(
    workload: Workload,
    candidates: Sequence[IndexCandidate],
    baseline: Measurement,
    singles: Dict[str, Measurement],
    sizes: Dict[str, int],
) -> CostModel:
    read_with: Dict[str, Dict[str, float]] = {}
    write_overhead: Dict[str, float] = {}
    for cand in candidates:
        m = singles[cand.name]
        read_with[cand.name] = dict(m.read_ms)
        overhead = 0.0
        for stmt in workload.writes:
            overhead += stmt.weight * max(0.0, m.write_ms[stmt.id] - baseline.write_ms[stmt.id])
        write_overhead[cand.name] = overhead
    return CostModel(
        workload=workload,
        candidates=list(candidates),
        base_read=dict(baseline.read_ms),
        base_write=dict(baseline.write_ms),
        read_with=read_with,
        write_overhead=write_overhead,
        sizes=dict(sizes),
    )


def surrogate_cost(model: CostModel, chosen: Sequence[str]) -> float:
    """Model cost in milliseconds for one weighted workload pass."""
    total = model.base_write_cost
    for name in chosen:
        total += model.write_overhead[name]
    for stmt in model.workload.reads:
        best = model.base_read[stmt.id]
        for name in chosen:
            best = min(best, model.read_with[name][stmt.id])
        total += stmt.weight * best
    return total


@dataclass
class SolveResult:
    chosen: List[str]
    objective: float
    dual_bound: float
    status: str
    seconds: float
    variables: int
    constraints: int
    forbidden: int = 0
    notes: List[str] = field(default_factory=list)

    @property
    def gap_percent(self) -> float:
        if self.objective <= 0:
            return 0.0
        return 100.0 * max(0.0, self.objective - self.dual_bound) / self.objective


def solve_exact(
    model: CostModel,
    budget_bytes: Optional[int] = None,
    max_indexes: Optional[int] = None,
    forbid: Sequence[FrozenSet[str]] = (),
    time_limit: float = 60.0,
) -> SolveResult:
    """Minimize the model cost subject to a byte budget, proving optimality.

    The formulation is an uncapacitated facility location with one knapsack side
    constraint: x selects indexes, y assigns each read statement to the one index
    that serves it (or to the no index option). Statements only get y columns for
    indexes that actually beat their no index time, which keeps the program small.
    """
    names = [c.name for c in model.candidates]
    nx = len(names)
    cost: List[float] = [model.write_overhead[name] for name in names]

    assign_rows: List[List[int]] = []
    link_rows: List[Tuple[int, int]] = []
    constant = model.base_write_cost
    for stmt in model.workload.reads:
        base = model.base_read[stmt.id]
        options = [(i, name) for i, name in enumerate(names) if model.read_with[name][stmt.id] < base]
        if not options:
            constant += stmt.weight * base
            continue
        cols: List[int] = []
        for i, name in options:
            col = len(cost)
            cost.append(stmt.weight * model.read_with[name][stmt.id])
            cols.append(col)
            link_rows.append((col, i))
        cols.append(len(cost))
        cost.append(stmt.weight * base)
        assign_rows.append(cols)

    n = len(cost)
    c_vec = np.asarray(cost, dtype=float)
    constraints = []

    if assign_rows:
        A_eq = np.zeros((len(assign_rows), n))
        for row, cols in enumerate(assign_rows):
            for col in cols:
                A_eq[row, col] = 1.0
        constraints.append(LinearConstraint(A_eq, 1.0, 1.0))

    if link_rows:
        A_link = np.zeros((len(link_rows), n))
        for row, (col, xcol) in enumerate(link_rows):
            A_link[row, col] = 1.0
            A_link[row, xcol] = -1.0
        constraints.append(LinearConstraint(A_link, -np.inf, 0.0))

    side_rows: List[List[float]] = []
    side_ub: List[float] = []
    if budget_bytes is not None:
        row = [0.0] * n
        for i, name in enumerate(names):
            row[i] = float(model.sizes[name])
        side_rows.append(row)
        side_ub.append(float(budget_bytes))
    if max_indexes is not None:
        row = [0.0] * n
        for i in range(nx):
            row[i] = 1.0
        side_rows.append(row)
        side_ub.append(float(max_indexes))
    for banned in forbid:
        row = [0.0] * n
        for i, name in enumerate(names):
            row[i] = 1.0 if name in banned else -1.0
        side_rows.append(row)
        side_ub.append(float(len(banned)) - 1.0)
    if side_rows:
        constraints.append(LinearConstraint(np.asarray(side_rows), -np.inf, np.asarray(side_ub)))

    started = time.perf_counter()
    res = milp(
        c=c_vec,
        constraints=constraints,
        integrality=np.ones(n),
        bounds=Bounds(0, 1),
        options={"time_limit": time_limit, "presolve": True},
    )
    seconds = time.perf_counter() - started
    rows = sum(int(np.atleast_2d(con.A).shape[0]) for con in constraints)
    if res.x is None:
        return SolveResult(
            chosen=[],
            objective=float("inf"),
            dual_bound=float("-inf"),
            status=str(res.message),
            seconds=seconds,
            variables=n,
            constraints=rows,
            forbidden=len(forbid),
        )
    chosen = [names[i] for i in range(nx) if res.x[i] > 0.5]
    dual = res.mip_dual_bound if res.mip_dual_bound is not None else float("-inf")
    return SolveResult(
        chosen=chosen,
        objective=float(res.fun) + constant,
        dual_bound=float(dual) + constant,
        status=str(res.message),
        seconds=seconds,
        variables=n,
        constraints=rows,
        forbidden=len(forbid),
    )


def greedy_ratio(model: CostModel, budget_bytes: Optional[int] = None) -> List[str]:
    """The standard heuristic: repeatedly take the best model saving per byte."""
    chosen: List[str] = []
    remaining = float("inf") if budget_bytes is None else float(budget_bytes)
    names = [c.name for c in model.candidates]
    while True:
        current = surrogate_cost(model, chosen)
        best_ratio = 0.0
        best_name = None
        for name in names:
            if name in chosen:
                continue
            size = max(model.sizes[name], 1)
            if size > remaining:
                continue
            saving = current - surrogate_cost(model, chosen + [name])
            if saving <= 0:
                continue
            ratio = saving / size
            if ratio > best_ratio:
                best_ratio = ratio
                best_name = name
        if best_name is None:
            return chosen
        chosen.append(best_name)
        remaining -= model.sizes[best_name]


def fits(model: CostModel, chosen: Sequence[str], budget_bytes: Optional[int]) -> bool:
    if budget_bytes is None:
        return True
    return sum(model.sizes[name] for name in chosen) <= budget_bytes
