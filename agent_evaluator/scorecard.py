"""Agent / pipeline scorecard from stored evaluations (v1.3.1) — no result files needed.

A host keeps each output's Gate results in its own database. :func:`scorecard` turns those
records into one card per agent (or pipeline): Gate averages over *measured* runs only, the pass
rate with a 95% Wilson interval, and a recent-vs-earlier change. Records scored with different
scoring rules are never mixed — only the newest rules version is used, and the others are
counted as ``excluded_other_versions``.

    from agent_evaluator.scorecard import EvalRecord, scorecard

    card = scorecard([EvalRecord(run_id="d1", gates={"A": {"score": 0.8, "passed": True}},
                                 scoring_version="1.2+output_checks", at="2026-12-08T10:00:00")])
    card["pass_rate"], card["pass_rate_ci"]
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

GATES = "ABCDEFG"
MIN_FOR_TREND = 6


@dataclass(frozen=True)
class EvalRecord:
    """One stored evaluation.

    Args:
        run_id: The output / run id.
        gates: ``{gate_id: {"score": float | None, "passed": bool, "not_measured": bool}}`` —
            the host's stored shape (``harness_groups`` groups with ``status`` also work).
        scoring_version: ``harness_groups["overall"]["scoring_version"]`` at evaluation time.
        at: ISO timestamp (sorts the records for the trend).
        tcr: Task completion rate of the run, if stored.
    """

    run_id: str
    gates: dict[str, Any] = field(default_factory=dict)
    scoring_version: str | None = None
    at: str | None = None
    tcr: float | None = None


def _version_key(v: str) -> tuple:
    head, _, tail = v.partition("+")
    nums = tuple(int(x) if x.isdigit() else 0 for x in head.split("."))
    return nums, tail


def _wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float] | None:
    if not n:
        return None
    p = k / n
    den = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)


def _measured(g: Any) -> bool:
    if not isinstance(g, dict) or g.get("not_measured") or g.get("score") is None:
        return False
    return g.get("status") not in ("n/a", "not_measured", "not_applicable")


def _passed(g: dict[str, Any]) -> bool:
    if "passed" in g:
        return bool(g["passed"])
    return (g.get("gate") or g.get("status")) == "pass"


def _run_passed(rec: EvalRecord) -> bool | None:
    measured = [g for gid, g in rec.gates.items() if gid in GATES and _measured(g)]
    if not measured:
        return None
    return all(_passed(g) for g in measured)


def scorecard(records: list[EvalRecord]) -> dict[str, Any]:
    """One card for the given records (one agent or pipeline).

    Returns:
        ``samples`` (records used), ``scoring_version``, ``excluded_other_versions``,
        ``gate_averages`` / ``gate_samples`` (measured runs only), ``pass_rate`` (every measured
        Gate passed) with ``pass_rate_ci`` (95% Wilson), ``avg_tcr`` and ``trend``
        (``{"earlier", "recent", "change"}`` pass rates of the older / newer half, when there
        are at least ``MIN_FOR_TREND`` judged runs), or ``samples == 0`` when nothing is left.
    """
    versions = sorted({r.scoring_version for r in records if r.scoring_version}, key=_version_key)
    latest = versions[-1] if versions else None
    used = [r for r in records if latest is None or r.scoring_version == latest]
    used.sort(key=lambda r: r.at or "")
    gate_values: dict[str, list[float]] = {gid: [] for gid in GATES}
    for r in used:
        for gid in GATES:
            g = r.gates.get(gid)
            if isinstance(g, dict) and _measured(g):
                gate_values[gid].append(float(g["score"]))
    judged = [p for p in (_run_passed(r) for r in used) if p is not None]
    passes = sum(judged)
    tcrs = [r.tcr for r in used if r.tcr is not None]
    trend = None
    if len(judged) >= MIN_FOR_TREND:
        half = len(judged) // 2
        earlier = sum(judged[:half]) / half
        recent = sum(judged[half:]) / (len(judged) - half)
        trend = {
            "earlier": round(earlier, 4),
            "recent": round(recent, 4),
            "change": round(recent - earlier, 4),
        }
    return {
        "samples": len(used),
        "scoring_version": latest,
        "excluded_other_versions": len(records) - len(used),
        "gate_averages": {
            gid: (round(sum(v) / len(v), 4) if v else None) for gid, v in gate_values.items()
        },
        "gate_samples": {gid: len(v) for gid, v in gate_values.items()},
        "pass_rate": round(passes / len(judged), 4) if judged else None,
        "pass_rate_ci": _wilson(passes, len(judged)),
        "judged_runs": len(judged),
        "avg_tcr": (sum(tcrs) / len(tcrs)) if tcrs else None,
        "trend": trend,
    }


def consecutive_failures(records: list[EvalRecord]) -> int:
    """v1.3.3 — how many of the newest runs in a row failed (a measured Gate did not pass), counting
    only records scored with the newest scoring rules. Runs with nothing measured end the streak."""
    versions = sorted({r.scoring_version for r in records if r.scoring_version}, key=_version_key)
    latest = versions[-1] if versions else None
    used = sorted(
        (r for r in records if latest is None or r.scoring_version == latest),
        key=lambda r: r.at or "",
        reverse=True,
    )
    streak = 0
    for r in used:
        if _run_passed(r) is not False:
            break
        streak += 1
    return streak


__all__ = ["EvalRecord", "MIN_FOR_TREND", "consecutive_failures", "scorecard"]
