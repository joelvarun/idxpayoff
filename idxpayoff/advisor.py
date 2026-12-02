"""Orchestration: profile, solve, refine, then verify every claim by measurement."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

from .candidates import IndexCandidate, enumerate_candidates
from .measure import Harness, Measurement
from .refine import RefinementLog, model_error_summary, refine
from .solve import (
    CostModel,
    SolveResult,
    build_cost_model,
    greedy_ratio,
    solve_exact,
    surrogate_cost,
)
from .workload import Workload, parse_size

BASELINE_NONE = "no-indexes"
BASELINE_ALL = "index-everything"
BASELINE_GREEDY = "ratio-greedy"
SEED_LABEL = "milp-seed"
RESULT_LABEL = "idxpayoff"


@dataclass
class ConfigResult:
    label: str
    chosen: List[str]
    index_bytes: int
    read_ms: float
    write_ms: float

    @property
    def total_ms(self) -> float:
        return self.read_ms + self.write_ms


@dataclass
class AdvisorResult:
    db_path: str
    workload: Workload
    budget_bytes: Optional[int]
    candidates: List[IndexCandidate]
    model: CostModel
    solve: SolveResult
    refinement: RefinementLog
    configs: Dict[str, ConfigResult]
    sensitivity: List[Dict[str, object]] = field(default_factory=list)
    frontier: List[Dict[str, object]] = field(default_factory=list)
    drift: Dict[str, float] = field(default_factory=dict)
    stats: Dict[str, float] = field(default_factory=dict)

    @property
    def chosen(self) -> List[str]:
        return self.configs[RESULT_LABEL].chosen

    def ddl(self) -> List[str]:
        by_name = {c.name: c for c in self.candidates}
        return [by_name[name].ddl for name in sorted(self.chosen)]

    def model_error(self) -> Dict[str, float]:
        return model_error_summary(self.refinement)


def scale_write_weights(model: CostModel, scale: float) -> CostModel:
    """Re-price the same measurements for a workload with a different write share."""
    return CostModel(
        workload=model.workload.scaled(scale),
        candidates=list(model.candidates),
        base_read=dict(model.base_read),
        base_write=dict(model.base_write),
        read_with={k: dict(v) for k, v in model.read_with.items()},
        write_overhead={k: v * scale for k, v in model.write_overhead.items()},
        sizes=dict(model.sizes),
    )


def resolve_budget(spec: Optional[str], total_candidate_bytes: int) -> Optional[int]:
    """Accept '8MB', '40%', or None meaning the whole candidate set."""
    if spec is None:
        return None
    text = str(spec).strip()
    if text.endswith("%"):
        return int(total_candidate_bytes * float(text[:-1]) / 100.0)
    return parse_size(text)


def _config(label: str, chosen: Sequence[str], m: Measurement, workload: Workload) -> ConfigResult:
    return ConfigResult(
        label=label,
        chosen=sorted(chosen),
        index_bytes=m.index_bytes,
        read_ms=m.read_cost(workload),
        write_ms=m.write_cost(workload),
    )


def advise(
    db_path: str,
    workload: Workload,
    budget: Optional[str] = None,
    max_candidates: int = 48,
    reps: int = 3,
    verify_rounds: int = 3,
    max_evaluations: int = 10,
    sensitivity_scales: Sequence[float] = (0.0, 0.25, 0.5, 1.0, 2.0, 4.0),
    pareto_fractions: Sequence[float] = (),
    verbose: bool = True,
) -> AdvisorResult:
    harness = Harness(db_path, workload, reps=reps, verbose=verbose)
    try:
        cands = enumerate_candidates(harness.conn, workload, max_candidates=max_candidates)
        if not cands:
            raise ValueError("no index candidates found for this workload")
        harness._log("candidates: %d over %d tables" % (len(cands), len({c.table for c in cands})))
        harness._log("profiling each candidate on its own (one index build each)")
        baseline, singles, sizes = harness.profile_singletons(cands)
        model = build_cost_model(workload, cands, baseline, singles, sizes)
        total_bytes = model.total_bytes()
        budget_bytes = resolve_budget(budget, total_bytes)
        harness._log(
            "candidate set totals %.2f MB, budget %s"
            % (
                total_bytes / 1e6,
                "unbounded" if budget_bytes is None else "%.2f MB" % (budget_bytes / 1e6),
            )
        )

        harness._log("solving the exact model optimum")
        solve = solve_exact(model, budget_bytes=budget_bytes)
        harness._log(
            "  %d variables, %d constraints, %.3f s, model cost %.2f ms, dual %.2f ms, gap %.4f%%"
            % (
                solve.variables,
                solve.constraints,
                solve.seconds,
                solve.objective,
                solve.dual_bound,
                solve.gap_percent,
            )
        )
        greedy = greedy_ratio(model, budget_bytes=budget_bytes)
        harness._log(
            "  ratio greedy model cost %.2f ms with %d indexes"
            % (surrogate_cost(model, greedy), len(greedy))
        )

        harness._log("refining against measured workload time")
        log = refine(
            harness,
            model,
            solve.chosen,
            budget_bytes=budget_bytes,
            max_evaluations=max_evaluations,
        )

        by_name = {c.name: c for c in cands}
        final = list(log.best_chosen) if log.best_chosen else list(solve.chosen)
        configs_to_measure = {
            BASELINE_NONE: [],
            BASELINE_ALL: list(cands),
            BASELINE_GREEDY: [by_name[n] for n in greedy],
            RESULT_LABEL: [by_name[n] for n in final],
        }
        seed_is_final = frozenset(final) == frozenset(solve.chosen)
        if not seed_is_final:
            configs_to_measure[SEED_LABEL] = [by_name[n] for n in solve.chosen]
        harness._log("verifying all configurations round robin")
        measured = harness.measure_many(configs_to_measure, rounds=verify_rounds)
        configs = {
            label: _config(label, [c.name for c in configs_to_measure[label]], m, workload)
            for label, m in measured.items()
        }
        if seed_is_final:
            # Refinement confirmed the seed. Reporting the identical index set
            # twice would only show measurement noise, so share the one result.
            configs[SEED_LABEL] = _config(
                SEED_LABEL, solve.chosen, measured[RESULT_LABEL], workload
            )

        frontier: List[Dict[str, object]] = []
        if pareto_fractions:
            harness._log("measuring the budget frontier, exact against ratio greedy")
            sweep: Dict[str, Sequence[IndexCandidate]] = {}
            meta: Dict[str, Dict[str, object]] = {}
            for frac in pareto_fractions:
                cap = int(total_bytes * frac)
                exact_at = solve_exact(model, budget_bytes=cap)
                greedy_at = greedy_ratio(model, budget_bytes=cap)
                for method, chosen in (("exact", exact_at.chosen), ("greedy", greedy_at)):
                    label = "%s@%d" % (method, round(frac * 100))
                    sweep[label] = [by_name[n] for n in chosen]
                    meta[label] = {
                        "method": method,
                        "fraction": frac,
                        "budget_bytes": cap,
                        "indexes": len(chosen),
                        "model_cost_ms": (
                            exact_at.objective if method == "exact" else surrogate_cost(model, chosen)
                        ),
                        "gap_percent": exact_at.gap_percent if method == "exact" else None,
                        "chosen": sorted(chosen),
                    }
            swept = harness.measure_many(sweep, rounds=max(1, verify_rounds - 1))
            for label, m in swept.items():
                entry = dict(meta[label])
                entry.update(
                    {
                        "label": label,
                        "measured_ms": m.weighted_cost(workload),
                        "read_ms": m.read_cost(workload),
                        "write_ms": m.write_cost(workload),
                        "index_bytes": m.index_bytes,
                    }
                )
                frontier.append(entry)
            frontier.sort(key=lambda e: (e["method"], e["fraction"]))

        sens: List[Dict[str, object]] = []
        for scale in sensitivity_scales:
            scaled = scale_write_weights(model, scale)
            res = solve_exact(scaled, budget_bytes=budget_bytes)
            chosen_bytes = sum(model.sizes[n] for n in res.chosen)
            sens.append(
                {
                    "write_scale": scale,
                    "indexes": len(res.chosen),
                    "bytes": chosen_bytes,
                    "model_cost_ms": res.objective,
                    "gap_percent": res.gap_percent,
                    "chosen": sorted(res.chosen),
                }
            )
            harness._log(
                "  write weight x%-5s -> %2d indexes, %6.2f MB, model cost %9.2f ms"
                % (scale, len(res.chosen), chosen_bytes / 1e6, res.objective)
            )

        first, last = harness.drift_check()
        return AdvisorResult(
            db_path=db_path,
            workload=workload,
            budget_bytes=budget_bytes,
            candidates=cands,
            model=model,
            solve=solve,
            refinement=log,
            configs=configs,
            sensitivity=sens,
            frontier=frontier,
            drift={"first_ms": first, "last_ms": last},
            stats={
                "index_builds": float(harness.index_builds),
                "statements_timed": float(harness.statements_timed),
                "candidate_bytes_total": float(total_bytes),
                "greedy_model_cost_ms": surrogate_cost(model, greedy),
                "sum_of_singleton_bytes": float(sum(model.sizes[n] for n in final)),
            },
        )
    finally:
        harness.clear()
        harness.close()
