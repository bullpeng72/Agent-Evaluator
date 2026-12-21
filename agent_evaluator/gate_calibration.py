"""
agent_evaluator.gate_calibration
==================================
v1.2 — do the Gate verdicts agree with people?

SPEC-022 (``integrations.llm_judge_calibration``) checks the LLM judge's scores against human
scores. This module checks the next layer: each Gate's pass / fail verdict (and score) against
a person's pass / fail call on the same run. It reports, per Gate:

- agreement rate and Cohen's kappa (chance-corrected),
- false passes (Gate passed, the person said fail) and false fails,
- the score threshold that would have agreed best with the people (``suggested_threshold``).

A Gate that was not measured on a run (``score`` None) is counted as ``unmeasured``, not as a
disagreement.

Example::

    from agent_evaluator.gate_calibration import GateLabel, calibrate_gates

    labels = [
        GateLabel(run_id="r1", harness_groups=report1["extra_metrics"]["harness_groups"],
                  human={"A": "pass", "G": "fail", "overall": "pass"}),
        GateLabel(run_id="r2", harness_groups="results/r2.json",
                  human={"A": "fail", "overall": "fail"}),
    ]
    report = calibrate_gates(labels)
    report["gates"]["G"]["false_pass_rate"]
"""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any, Union

_PASS = {"pass", "passed", "ok", "good", "true", "1", "yes", "합격", "통과"}
_FAIL = {"fail", "failed", "bad", "false", "0", "no", "불합격", "실패"}


@dataclasses.dataclass
class GateLabel:
    """One run with a person's verdicts.

    Args:
        run_id: Identifier (reports only).
        harness_groups: The run's ``harness_groups`` dict, a full report dict (with
            ``extra_metrics.harness_groups``), or a path to a saved report JSON.
        human: ``{gate_id: verdict}`` — ``"pass"`` / ``"fail"`` (or bool); ``"overall"`` for
            the run as a whole.
    """

    run_id: str
    harness_groups: Union[dict[str, Any], str, Path]
    human: dict[str, Any]
    # v1.5.0 — the run's slice (a pipeline, a profile …) and where the verdict came from
    # ("approval", "edit", "feedback", "code_outcome" …). Both optional.
    group: str | None = None
    source: str | None = None


def load_harness_groups(source: Union[dict[str, Any], str, Path]) -> dict[str, Any]:
    """``harness_groups`` from a dict or a report file (``extra_metrics.harness_groups``,
    top-level ``harness_groups``, or the groups themselves)."""
    data: Any = source
    if isinstance(source, (str, Path)):
        data = json.loads(Path(source).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("harness_groups must be a dict or a JSON report path")
    for path in (("extra_metrics", "harness_groups"), ("harness_groups",)):
        cur: Any = data
        for key in path:
            cur = cur.get(key) if isinstance(cur, dict) else None
        if isinstance(cur, dict):
            return cur
    return data


def _verdict(value: Any) -> bool | None:
    """True = pass, False = fail, None = unknown."""
    if isinstance(value, bool):
        return value
    v = str(value).strip().lower()
    if v in _PASS:
        return True
    if v in _FAIL:
        return False
    return None


def _gate_verdict(group: dict[str, Any], warn_as: str) -> bool | None:
    status = str(group.get("status") or group.get("gate") or "").lower()
    if group.get("score") is None and "score" in group:
        return None
    if status == "pass":
        return True
    if status == "fail":
        return False
    if status == "warn":
        return warn_as == "pass"
    return None


def _kappa(pairs: list[tuple[bool, bool]]) -> float | None:
    n = len(pairs)
    if n == 0:
        return None
    po = sum(1 for g, h in pairs if g == h) / n
    pg = sum(1 for g, _ in pairs if g) / n
    ph = sum(1 for _, h in pairs if h) / n
    pe = pg * ph + (1 - pg) * (1 - ph)
    if pe >= 1.0:
        return 1.0 if po == 1.0 else 0.0
    return (po - pe) / (1 - pe)


def _best_threshold(scored: list[tuple[float, bool]]) -> tuple[float | None, float | None]:
    """The score cut (pass when score ≥ cut) that agrees best with the people."""
    if not scored:
        return None, None
    cuts = sorted({s for s, _ in scored} | {1.01})
    best: tuple[float | None, float] = (None, -1.0)
    for c in cuts:
        agree = sum(1 for s, h in scored if (s >= c) == h) / len(scored)
        if agree > best[1]:
            best = (c, agree)
    cut = best[0]
    return (round(min(cut, 1.0), 4) if cut is not None else None), round(best[1], 4)


def calibrate_gates(labels: list[GateLabel], warn_as: str = "fail") -> dict[str, Any]:
    """Compare Gate verdicts with human verdicts.

    Args:
        labels: Runs with human verdicts.
        warn_as: How a Gate's ``"warn"`` counts — ``"fail"`` (default) or ``"pass"``.

    Returns:
        ``{"runs": n, "gates": {gate_id: {n, unmeasured, agreement, kappa, false_passes,
        false_fails, false_pass_rate, false_fail_rate, suggested_threshold,
        agreement_at_threshold}}, "disagreements": [{run_id, gate, gate_verdict, human}]}``.
    """
    if warn_as not in ("fail", "pass"):
        raise ValueError('warn_as must be "fail" or "pass"')
    per_gate: dict[str, dict[str, Any]] = {}
    disagreements: list[dict[str, Any]] = []
    for label in labels:
        groups = load_harness_groups(label.harness_groups)
        for gate_id, human_raw in (label.human or {}).items():
            human = _verdict(human_raw)
            if human is None:
                continue
            acc = per_gate.setdefault(gate_id, {"pairs": [], "scored": [], "unmeasured": 0})
            group = groups.get(gate_id)
            if not isinstance(group, dict):
                acc["unmeasured"] += 1
                continue
            gate = _gate_verdict(group, warn_as)
            if gate is None:
                acc["unmeasured"] += 1
                continue
            acc["pairs"].append((gate, human))
            if isinstance(group.get("score"), (int, float)):
                acc["scored"].append((float(group["score"]), human))
            if gate != human:
                disagreements.append({"run_id": label.run_id, "gate": gate_id,
                                      "gate_verdict": "pass" if gate else "fail",
                                      "human": "pass" if human else "fail",
                                      "score": group.get("score")})
    out: dict[str, Any] = {}
    for gate_id, acc in sorted(per_gate.items()):
        pairs = acc["pairs"]
        n = len(pairs)
        false_passes = sum(1 for g, h in pairs if g and not h)
        false_fails = sum(1 for g, h in pairs if not g and h)
        human_fails = sum(1 for _, h in pairs if not h)
        human_passes = n - human_fails
        kappa = _kappa(pairs)
        cut, agree_at = _best_threshold(acc["scored"])
        out[gate_id] = {
            "n": n,
            "unmeasured": acc["unmeasured"],
            "agreement": round(sum(1 for g, h in pairs if g == h) / n, 4) if n else None,
            "kappa": round(kappa, 4) if kappa is not None else None,
            "false_passes": false_passes,
            "false_fails": false_fails,
            # of the runs people failed, how many the Gate let through (and vice versa)
            "false_pass_rate": round(false_passes / human_fails, 4) if human_fails else None,
            "false_fail_rate": round(false_fails / human_passes, 4) if human_passes else None,
            "suggested_threshold": cut,
            "agreement_at_threshold": agree_at,
        }
    return {"runs": len(labels), "warn_as": warn_as, "gates": out,
            "disagreements": disagreements}


# ---- v1.5.0: per-slice calibration and threshold advice ----------------------------------------
MIN_SAMPLES = 10
MIN_GAIN = 0.05


def calibrate_by_group(labels: list[GateLabel], warn_as: str = "fail") -> dict[str, Any]:
    """:func:`calibrate_gates` for all labels and for each ``label.group`` — Gates mean different
    things in a code pipeline and a report pipeline, so one bar rarely fits both.

    Returns ``{"overall": {...}, "groups": {group: {...}}, "sources": {source: n}}``."""
    groups: dict[str, list[GateLabel]] = {}
    sources: dict[str, int] = {}
    for label in labels:
        if label.group:
            groups.setdefault(label.group, []).append(label)
        key = label.source or "unknown"
        sources[key] = sources.get(key, 0) + 1
    return {
        "overall": calibrate_gates(labels, warn_as),
        "groups": {g: calibrate_gates(ls, warn_as) for g, ls in sorted(groups.items())},
        "sources": sources,
    }


def recommend_thresholds(
    report: dict[str, Any],
    current: dict[str, float] | None = None,
    *,
    min_samples: int = MIN_SAMPLES,
    min_gain: float = MIN_GAIN,
    group: str | None = None,
) -> list[dict[str, Any]]:
    """Advice per Gate from a :func:`calibrate_gates` report — change a bar only when worth it.

    Each item: ``{"gate", "group", "n", "current", "suggested", "agreement_now",
    "agreement_at_suggested", "action", "reason"}`` with ``action`` one of ``"change"`` (enough
    samples and agreement rises by at least ``min_gain``), ``"keep"`` or ``"too_few"``. Nothing is
    applied — a person decides."""
    out = []
    for gid, g in sorted((report.get("gates") or {}).items()):
        if gid == "overall" or not isinstance(g, dict):
            continue
        n = int(g.get("n") or 0)
        now, cut = g.get("agreement"), g.get("suggested_threshold")
        at = g.get("agreement_at_threshold")
        cur = (current or {}).get(gid)
        item = {"gate": gid, "group": group, "n": n, "current": cur, "suggested": cut,
                "agreement_now": now, "agreement_at_suggested": at}
        if n < min_samples:
            item.update(action="too_few", reason=f"only {n} judged outputs (need {min_samples})")
        elif cut is None or at is None or now is None or at - now < min_gain or (
                cur is not None and abs(float(cut) - float(cur)) < 1e-9):
            item.update(action="keep", reason="the current bar agrees with people about as well")
        else:
            item.update(action="change",
                        reason=f"agreement {now:.0%} → {at:.0%} at {cut} on {n} judged outputs")
        out.append(item)
    return out


# ---- v1.5.1 (SPEC-046): is a Gate's verdict trustworthy enough to use as evidence? ------------
TRUST_KAPPA_MIN = 0.6
TRUST_MIN_SAMPLES = 30


def gate_trust(
    report: dict[str, Any] | None,
    kappa_min: float = TRUST_KAPPA_MIN,
    min_samples: int = TRUST_MIN_SAMPLES,
) -> dict[str, Any]:
    """Which Gates agree with people often enough to trust as evidence.

    Ported from a production platform's quarterly calibration check (field-tested
    ``kappa_min``/``min_samples`` defaults) — too few judged outputs or an unmeasurable kappa is
    "not yet decided" (``None``), never counted as untrustworthy.

    Args:
        report: A :func:`calibrate_gates` report, or one slice of :func:`calibrate_by_group`
            (``["overall"]`` or ``["groups"][name]``) — anything with a ``"gates"`` dict of
            ``{gate_id: {"n", "kappa", ...}}``.
        kappa_min: The chance-corrected agreement a Gate needs to be trusted.
        min_samples: Judged outputs needed before ``kappa`` is trusted at all.

    Returns:
        ``{"kappa_min", "min_samples", "gates": {gate_id: {"n", "kappa", "trusted"}},
        "excluded": [...], "untested": [...], "overall_trusted": bool | None}`` — ``trusted`` is
        ``True``/``False`` once there is enough evidence, else ``None``.

    Raises:
        ValueError: ``kappa_min`` outside ``[-1.0, 1.0]`` or ``min_samples < 1``.
    """
    if not -1.0 <= kappa_min <= 1.0:
        raise ValueError("kappa_min must be between -1.0 and 1.0")
    if min_samples < 1:
        raise ValueError("min_samples must be at least 1")
    gates = (report or {}).get("gates") if isinstance(report, dict) else None
    gates = gates if isinstance(gates, dict) else {}

    def _judge(g: Any) -> tuple[int, float | None, bool | None]:
        n = int((g or {}).get("n") or 0)
        kappa = (g or {}).get("kappa")
        kappa = float(kappa) if isinstance(kappa, (int, float)) else None
        trusted = None if n < min_samples or kappa is None else kappa >= kappa_min
        return n, kappa, trusted

    out = {}
    for gid, g in gates.items():
        n, kappa, trusted = _judge(g)
        out[gid] = {"n": n, "kappa": kappa, "trusted": trusted}
    overall_trusted = _judge(gates.get("overall"))[2] if "overall" in gates else None
    return {
        "kappa_min": kappa_min,
        "min_samples": min_samples,
        "gates": out,
        "excluded": sorted(gid for gid, g in out.items() if g["trusted"] is False),
        "untested": sorted(gid for gid, g in out.items() if g["trusted"] is None),
        "overall_trusted": overall_trusted,
    }

