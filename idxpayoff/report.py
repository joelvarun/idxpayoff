"""Human readable report and the JSON artifact the chart script consumes."""

from __future__ import annotations

import json
import os
from typing import Dict, List

from .advisor import (
    BASELINE_ALL,
    BASELINE_GREEDY,
    BASELINE_NONE,
    RESULT_LABEL,
    SEED_LABEL,
    AdvisorResult,
)

ORDER = [BASELINE_NONE, BASELINE_ALL, BASELINE_GREEDY, SEED_LABEL, RESULT_LABEL]


def _mb(value: float) -> str:
    return "%.2f MB" % (value / 1e6)


def text_report(result: AdvisorResult) -> str:
    out: List[str] = []
    workload = result.workload
    out.append(
        "workload %s: %d read statements (weight %.0f), %d write batches (weight %.0f)"
        % (
            workload.name,
            len(workload.reads),
            workload.read_weight_total,
            len(workload.writes),
            workload.write_weight_total,
        )
    )
    out.append("database %s" % result.db_path)
    out.append(
        "candidates %d, total %s, budget %s"
        % (
            len(result.candidates),
            _mb(result.stats["candidate_bytes_total"]),
            "unbounded" if result.budget_bytes is None else _mb(result.budget_bytes),
        )
    )
    out.append("")
    out.append(
        "exact model solve: %d variables, %d constraints, %.3f s"
        % (result.solve.variables, result.solve.constraints, result.solve.seconds)
    )
    out.append(
        "  model cost %.2f ms, HiGHS dual bound %.2f ms, proven gap %.4f%%"
        % (result.solve.objective, result.solve.dual_bound, result.solve.gap_percent)
    )
    err = result.model_error()
    out.append(
        "  per candidate model error against measurement: mean %.1f%%, worst %+.1f%% over %d configurations"
        % (err["mean_abs_percent"], err["worst_percent"], int(err["count"]))
    )
    out.append(
        "  refinement improved the measured seed by %.1f%% in %d evaluations"
        % (result.refinement.improvement_percent, result.refinement.evaluations)
    )
    out.append("")
    header = "%-17s %8s %10s %10s %11s %10s" % (
        "configuration",
        "indexes",
        "read ms",
        "write ms",
        "total ms",
        "bytes",
    )
    out.append(header)
    out.append("-" * len(header))
    for label in [lbl for lbl in ORDER if lbl in result.configs]:
        cfg = result.configs[label]
        out.append(
            "%-17s %8d %10.2f %10.2f %11.2f %10s"
            % (label, len(cfg.chosen), cfg.read_ms, cfg.write_ms, cfg.total_ms, _mb(cfg.index_bytes))
        )
    out.append("")
    best = result.configs[RESULT_LABEL]
    out.append("relative to the chosen set (lower than 1.00 means the other configuration wins)")
    for label in [lbl for lbl in ORDER if lbl in result.configs]:
        if label == RESULT_LABEL:
            continue
        other = result.configs[label]
        time_ratio = other.total_ms / best.total_ms if best.total_ms else float("inf")
        space_ratio = other.index_bytes / best.index_bytes if best.index_bytes else 0.0
        note = "" if label != BASELINE_ALL else "   (ignores the byte budget)"
        out.append(
            "  %-17s time x%.2f, index space x%.2f%s" % (label, time_ratio, space_ratio, note)
        )
    out.append("")
    out.append(
        "drift check on the no index configuration: %.2f ms at the start, %.2f ms at the end"
        % (result.drift.get("first_ms", 0.0), result.drift.get("last_ms", 0.0))
    )
    out.append(
        "measurement cost: %d index builds, %d timed statement executions"
        % (int(result.stats["index_builds"]), int(result.stats["statements_timed"]))
    )
    out.append("")
    out.append("chosen indexes")
    for ddl in result.ddl():
        out.append("  %s;" % ddl)
    return "\n".join(out)


def as_dict(result: AdvisorResult) -> Dict[str, object]:
    by_name = {c.name: c for c in result.candidates}
    model = result.model
    try:
        db_label = os.path.relpath(result.db_path).replace(os.sep, "/")
    except ValueError:
        db_label = os.path.basename(result.db_path)
    return {
        "db": db_label,
        "workload": {
            "name": result.workload.name,
            "reads": [{"id": r.id, "weight": r.weight, "sql": r.sql} for r in result.workload.reads],
            "writes": [
                {"id": w.id, "weight": w.weight, "sql": w.sql} for w in result.workload.writes
            ],
        },
        "budget_bytes": result.budget_bytes,
        "candidates": [
            {
                "name": c.name,
                "label": c.label,
                "bytes": model.sizes[c.name],
                "write_overhead_ms": model.write_overhead[c.name],
                "read_gain_ms": model.base_read_cost
                - sum(r.weight * model.read_with[c.name][r.id] for r in result.workload.reads),
            }
            for c in result.candidates
        ],
        "solve": {
            "objective_ms": result.solve.objective,
            "dual_bound_ms": result.solve.dual_bound,
            "gap_percent": result.solve.gap_percent,
            "variables": result.solve.variables,
            "constraints": result.solve.constraints,
            "seconds": result.solve.seconds,
            "status": result.solve.status,
            "chosen": sorted(result.solve.chosen),
        },
        "refinement": {
            "improvement_percent": result.refinement.improvement_percent,
            "evaluations": result.refinement.evaluations,
            "model_error": result.model_error(),
            "steps": [
                {
                    "kind": s.kind,
                    "indexes": len(s.chosen),
                    "chosen": [by_name[n].label for n in s.chosen],
                    "predicted_ms": s.predicted_ms,
                    "measured_ms": s.measured_ms,
                    "index_bytes": s.index_bytes,
                    "accepted": s.accepted,
                }
                for s in result.refinement.steps
            ],
        },
        "configs": {
            label: {
                "indexes": len(cfg.chosen),
                "labels": [by_name[n].label for n in cfg.chosen],
                "read_ms": cfg.read_ms,
                "write_ms": cfg.write_ms,
                "total_ms": cfg.total_ms,
                "index_bytes": cfg.index_bytes,
            }
            for label, cfg in result.configs.items()
        },
        "sensitivity": result.sensitivity,
        "frontier": result.frontier,
        "drift": result.drift,
        "stats": result.stats,
        "ddl": result.ddl(),
    }


def write_json(result: AdvisorResult, path: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(as_dict(result), fh, indent=2, sort_keys=False)
