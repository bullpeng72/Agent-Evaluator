"""Do the warnings people see match what they decide? (v1.3.1)

``gate_calibration`` compares each Gate's verdict with a person's pass / fail. A product that shows
"what to check" next to every output also needs the two numbers its users feel directly:

* **false-warning rate** — of the outputs a person *approved*, the share that carried at least one
  warning (warnings the person did not need);
* **missed-problem rate** — of the outputs a person *rejected*, the share that carried no warning.

Labels arrive later than the evaluation (an approval, a rejection with a reason, a person's edit),
so they are given as plain records::

    from agent_evaluator.outcomes import OutcomeLabel, finding_accuracy

    labels = [
        OutcomeLabel("d1", human="pass", findings=["gate_d"]),
        OutcomeLabel("d2", human="fail", findings=[], reason="wrong total"),
    ]
    finding_accuracy(labels)["false_warning_rate"]   # 1.0
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

MIN_SAMPLES = 10


@dataclass(frozen=True)
class OutcomeLabel:
    """A person's decision on one evaluated output.

    Args:
        run_id: The output / run identifier.
        human: ``"pass"`` (approved / accepted) or ``"fail"`` (rejected / reworked).
        findings: Codes of the warnings shown for this output (e.g. ``output_findings`` codes, or
            the host's own ids). Empty = the output was shown as having nothing to check.
        reason: The person's reason, if any (kept for the examples).
        source: Where the label came from (``"approval"``, ``"edit"``, ``"rework"`` …).
    """

    run_id: str
    human: str
    findings: list[str] = field(default_factory=list)
    reason: str | None = None
    source: str = "approval"


def _kappa(pairs: list[tuple[bool, bool]]) -> float | None:
    n = len(pairs)
    if not n:
        return None
    agree = sum(1 for a, b in pairs if a == b) / n
    pa = sum(1 for a, _ in pairs if a) / n
    pb = sum(1 for _, b in pairs if b) / n
    chance = pa * pb + (1 - pa) * (1 - pb)
    if chance >= 1.0:
        return None  # one class only — kappa is undefined
    return round((agree - chance) / (1 - chance), 4)


def _rate(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def finding_accuracy(labels: list[OutcomeLabel], examples: int = 10) -> dict[str, Any]:
    """Agreement between "has something to check" and the people's decisions.

    Returns:
        ``samples``, ``approved``, ``rejected``, ``false_warning_rate``, ``missed_problem_rate``,
        ``kappa`` (warning shown vs rejected), ``enough`` (``samples >= MIN_SAMPLES`` and both
        decisions present), ``by_code`` (per warning code: ``shown``, ``on_approved``,
        ``on_rejected``, ``precision`` = share shown on rejected outputs) and ``false_warnings`` /
        ``missed_problems`` (the latest ``examples`` run ids with their codes / reasons).
    """
    rows = [lb for lb in labels if lb.human in ("pass", "fail")]
    approved = [lb for lb in rows if lb.human == "pass"]
    rejected = [lb for lb in rows if lb.human == "fail"]
    false_warn = [lb for lb in approved if lb.findings]
    missed = [lb for lb in rejected if not lb.findings]
    by_code: dict[str, dict[str, Any]] = {}
    for lb in rows:
        for code in dict.fromkeys(lb.findings):
            c = by_code.setdefault(code, {"shown": 0, "on_approved": 0, "on_rejected": 0})
            c["shown"] += 1
            c["on_approved" if lb.human == "pass" else "on_rejected"] += 1
    for c in by_code.values():
        c["precision"] = _rate(c["on_rejected"], c["shown"])
    return {
        "samples": len(rows),
        "approved": len(approved),
        "rejected": len(rejected),
        "false_warning_rate": _rate(len(false_warn), len(approved)),
        "missed_problem_rate": _rate(len(missed), len(rejected)),
        "kappa": _kappa([(bool(lb.findings), lb.human == "fail") for lb in rows]),
        "enough": len(rows) >= MIN_SAMPLES and bool(approved) and bool(rejected),
        "min_samples": MIN_SAMPLES,
        "by_code": dict(sorted(by_code.items(), key=lambda kv: -kv[1]["shown"])),
        "false_warnings": [
            {"run_id": lb.run_id, "findings": list(lb.findings)} for lb in false_warn
        ][-examples:],
        "missed_problems": [
            {"run_id": lb.run_id, "reason": lb.reason, "source": lb.source} for lb in missed
        ][-examples:],
    }


__all__ = ["MIN_SAMPLES", "OutcomeLabel", "finding_accuracy"]
