"""Measured refinement: the surrogate proposes, the database decides.

The per candidate cost model ignores index interaction, and interaction is not a
rounding error. Two indexes on opposite sides of a join can cooperate and beat
the model by an order of magnitude, while a larger index set can also push the
planner into a worse choice than it made before. So the exact MILP solution is
treated as a seed, not as an answer: each proposal is materialized, measured,
and kept only if the real workload got faster. Rejected configurations are fed
back to the solver as no good cuts, so the next proposal is a genuinely new
configuration rather than the same one again.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

from .measure import Harness
from .solve import CostModel, solve_exact, surrogate_cost


@dataclass
class RefinementStep:
    kind: str
    chosen: List[str]
    predicted_ms: float
    measured_ms: float
    index_bytes: int
    accepted: bool

    @property
    def model_error_percent(self) -> float:
        if self.predicted_ms <= 0:
            return 0.0
        return 100.0 * (self.measured_ms - self.predicted_ms) / self.predicted_ms


@dataclass
class RefinementLog:
    steps: List[RefinementStep] = field(default_factory=list)
    best_chosen: List[str] = field(default_factory=list)
    best_measured_ms: float = float("inf")
    best_index_bytes: int = 0
    evaluations: int = 0

    @property
    def seed_measured_ms(self) -> float:
        return self.steps[0].measured_ms if self.steps else float("inf")

    @property
    def improvement_percent(self) -> float:
        seed = self.seed_measured_ms
        if seed in (0.0, float("inf")):
            return 0.0
        return 100.0 * (seed - self.best_measured_ms) / seed


def _fits(model: CostModel, chosen: Sequence[str], budget: Optional[int]) -> bool:
    if budget is None:
        return True
    return sum(model.sizes[name] for name in chosen) <= budget


def _local_moves(
    model: CostModel, incumbent: Sequence[str], budget: Optional[int]
) -> List[Tuple[str, List[str]]]:
    """Every single index add, drop and swap that respects the byte budget."""
    names = [c.name for c in model.candidates]
    incumbent = list(incumbent)
    moves: List[Tuple[str, List[str]]] = []
    for name in incumbent:
        moves.append(("drop", [n for n in incumbent if n != name]))
    for name in names:
        if name in incumbent:
            continue
        trial = incumbent + [name]
        if _fits(model, trial, budget):
            moves.append(("add", trial))
    for out in incumbent:
        for name in names:
            if name in incumbent:
                continue
            trial = [n for n in incumbent if n != out] + [name]
            if _fits(model, trial, budget):
                moves.append(("swap", trial))
    return moves


def refine(
    harness: Harness,
    model: CostModel,
    seed: Sequence[str],
    budget_bytes: Optional[int] = None,
    max_evaluations: int = 10,
    proposals_per_round: int = 3,
    tolerance: float = 0.05,
    passes: int = 2,
) -> RefinementLog:
    """Hill climb on measured workload time, seeded by the exact model optimum.

    `tolerance` is the margin a proposal must clear before it displaces the
    incumbent, so run to run variation alone cannot move the answer, and
    `passes` is how many timing passes each proposal gets.
    """
    log = RefinementLog()
    by_name = {c.name: c for c in model.candidates}
    seen: Set[FrozenSet[str]] = set()
    cuts: List[FrozenSet[str]] = []

    def evaluate(kind: str, chosen: Sequence[str]) -> Optional[RefinementStep]:
        key = frozenset(chosen)
        if key in seen:
            return None
        seen.add(key)
        m = harness.measure([by_name[n] for n in chosen], use_cache=False, passes=passes)
        step = RefinementStep(
            kind=kind,
            chosen=sorted(chosen),
            predicted_ms=surrogate_cost(model, list(chosen)),
            measured_ms=m.weighted_cost(model.workload),
            index_bytes=m.index_bytes,
            accepted=False,
        )
        log.steps.append(step)
        log.evaluations += 1
        return step

    first = evaluate("seed", list(seed))
    if first is None:
        return log
    first.accepted = True
    incumbent = list(first.chosen)
    log.best_chosen = list(incumbent)
    log.best_measured_ms = first.measured_ms
    log.best_index_bytes = first.index_bytes
    cuts.append(frozenset(incumbent))
    harness._log(
        "  seed measured %.2f ms (model said %.2f ms, error %+.1f%%)"
        % (first.measured_ms, first.predicted_ms, first.model_error_percent)
    )

    while log.evaluations < max_evaluations:
        proposals: List[Tuple[str, List[str]]] = []
        alt = solve_exact(model, budget_bytes=budget_bytes, forbid=cuts, time_limit=20.0)
        if alt.chosen and frozenset(alt.chosen) not in seen:
            proposals.append(("milp-cut", list(alt.chosen)))
        moves = [mv for mv in _local_moves(model, incumbent, budget_bytes) if frozenset(mv[1]) not in seen]
        moves.sort(key=lambda mv: surrogate_cost(model, mv[1]))
        proposals.extend(moves[:proposals_per_round])
        # The model is optimistic about reads and additive about writes, so it
        # rarely ranks a removal highly even when the index is not paying for
        # itself. Always try the most promising drops as well.
        drops = [mv for mv in moves if mv[0] == "drop"]
        for mv in drops[:max(1, proposals_per_round - 1)]:
            if mv not in proposals:
                proposals.append(mv)
        if not proposals:
            break

        round_best: Optional[RefinementStep] = None
        for kind, chosen in proposals:
            if log.evaluations >= max_evaluations:
                break
            step = evaluate(kind, chosen)
            if step is None:
                continue
            harness._log(
                "  %-9s %2d indexes %8.1f KB  measured %8.2f ms  (model %8.2f ms, %+.1f%%)"
                % (
                    kind,
                    len(step.chosen),
                    step.index_bytes / 1024.0,
                    step.measured_ms,
                    step.predicted_ms,
                    step.model_error_percent,
                )
            )
            cuts.append(frozenset(step.chosen))
            if round_best is None or step.measured_ms < round_best.measured_ms:
                round_best = step

        if round_best is None:
            break
        if round_best.measured_ms < log.best_measured_ms * (1.0 - tolerance):
            round_best.accepted = True
            incumbent = list(round_best.chosen)
            log.best_chosen = list(incumbent)
            log.best_measured_ms = round_best.measured_ms
            log.best_index_bytes = round_best.index_bytes
            harness._log("  accepted %s (%.2f ms)" % (round_best.kind, round_best.measured_ms))
        else:
            break

    return log


def model_error_summary(log: RefinementLog) -> Dict[str, float]:
    """How wrong the per candidate model was across everything measured."""
    if not log.steps:
        return {"count": 0.0, "mean_abs_percent": 0.0, "worst_percent": 0.0}
    errors = [abs(step.model_error_percent) for step in log.steps]
    signed = [step.model_error_percent for step in log.steps]
    return {
        "count": float(len(errors)),
        "mean_abs_percent": sum(errors) / len(errors),
        "worst_percent": max(signed, key=abs),
    }
