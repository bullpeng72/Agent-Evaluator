"""Multi-stage runs (AI jobs / pipelines) — stage verdicts and the run as a whole (v1.3.2).

A pipeline runs several stages; each stage's output is evaluated on its own (Gates A–G plus any
host checks). Hosts then decide whether a stage passes, whether the run passed, and — when it did
not — where the failure started. These rules are general, so they live here instead of in each
host::

    from agent_evaluator.pipeline_runs import StageResult, evaluate_run, stage_pass_ratio

    ratio = stage_pass_ratio(gate_scores, include=["A", "numeric_grounding"])
    run = evaluate_run([
        StageResult("요구사항", scores1),
        StageResult("구현", scores2, include=["A"]),
    ])
    run["first_failing_stage"]

A check is a dict with ``passed`` (and optionally ``not_measured`` / ``advisory``): the stored
shape of ``evaluate_gate_scores`` and of host checks. Not-measured and advisory checks never block.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

DEFAULT_STAGE_THRESHOLD = 1.0


def _counted(
    checks: dict[str, Any], include: Iterable[str] | None
) -> list[tuple[str, dict[str, Any]]]:
    wanted = set(include) if include is not None else None
    out = []
    for key, g in (checks or {}).items():
        if wanted is not None and key not in wanted:
            continue
        if not isinstance(g, dict) or g.get("not_measured") or g.get("advisory"):
            continue
        out.append((key, g))
    return out


def stage_pass_ratio(checks: dict[str, Any], include: Iterable[str] | None = None) -> float:
    """Share of the counted checks that passed — ``include`` limits which checks count (a stage's
    own list; checks outside it are still recorded and shown). Not-measured and advisory checks are
    not counted; with nothing counted the ratio is 1.0 (no evidence to block on)."""
    counted = _counted(checks, include)
    if not counted:
        return 1.0
    return sum(1 for _k, g in counted if g.get("passed")) / len(counted)


@dataclass(frozen=True)
class StageResult:
    """One stage attempt.

    Args:
        name: Stage name.
        checks: The stage output's checks (``{code: {"passed", "score", ...}}``).
        include: Checks that decide this stage (None = all measured, non-advisory checks).
        threshold: Pass ratio needed (default 1.0 — every counted check passes).
        attempt: 1 for the first run of the stage, 2+ for reworks.
    """

    name: str
    checks: dict[str, Any] = field(default_factory=dict)
    include: list[str] | None = None
    threshold: float = DEFAULT_STAGE_THRESHOLD
    attempt: int = 1


def stage_verdict(stage: StageResult) -> dict[str, Any]:
    """``{"name", "attempt", "pass_ratio", "passed", "failing": [codes]}``."""
    counted = _counted(stage.checks, stage.include)
    ratio = stage_pass_ratio(stage.checks, stage.include)
    return {
        "name": stage.name,
        "attempt": stage.attempt,
        "pass_ratio": round(ratio, 4),
        "passed": ratio >= stage.threshold,
        "failing": [k for k, g in counted if not g.get("passed")],
    }


def evaluate_run(stages: list[StageResult]) -> dict[str, Any]:
    """The run as a whole: it passes when the latest attempt of every stage passed.

    Returns:
        ``passed``, ``stages`` (verdict per attempt, in order), ``first_failing_stage`` (the
        earliest stage whose *first* attempt failed — where the trouble started, even if a rework
        fixed it later), ``still_failing`` (stages whose latest attempt failed) and ``reworks``
        (number of repeated attempts).
    """
    verdicts = [stage_verdict(s) for s in stages]
    latest: dict[str, dict[str, Any]] = {}
    first: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for v in verdicts:
        if v["name"] not in first:
            first[v["name"]] = v
            order.append(v["name"])
        latest[v["name"]] = v
    first_failing = next((n for n in order if not first[n]["passed"]), None)
    still = [n for n in order if not latest[n]["passed"]]
    return {
        "passed": bool(order) and not still,
        "stages": verdicts,
        "first_failing_stage": first_failing,
        "still_failing": still,
        "reworks": sum(1 for v in verdicts if v["attempt"] > 1),
    }


__all__ = [
    "DEFAULT_STAGE_THRESHOLD",
    "StageResult",
    "evaluate_run",
    "stage_pass_ratio",
    "stage_verdict",
]
