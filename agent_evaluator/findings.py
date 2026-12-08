"""What to check in an output — one structured list (v1.3.0).

A host showing evaluation results next to a production output needs *what is wrong and how it was
measured*, not a dashboard. :func:`output_findings` merges the Gate results (``harness_groups``) and
the output checks (``task.extra["output_signals"]``, see ``PerformanceMonitor(output_checks=True)``)
into one list a UI can render or translate by ``code``::

    report = monitor.generate_report()
    for f in output_findings(report.extra_metrics["harness_groups"], monitor.tasks):
        print(f["severity"], f["code"], f["title"], f["measured"], f["target"])

Each finding: ``code`` (stable id), ``severity`` ("fail" | "warn"), ``gate`` (A–G or None),
``title`` (English), ``measured`` / ``target`` (numbers or text, None when not applicable),
``detail`` (dict, e.g. the unsupported figures) and ``anchor`` (the report section, e.g. "gate-d").
Gates that were not measured are not findings — they are listed by :func:`not_measured`.
"""

from __future__ import annotations

from typing import Any

GATE_TITLES = {
    "A": "Task completion and answer quality are below target",
    "B": "Tool use does not match what the output claims",
    "C": "The answer may not be reliable",
    "D": "The response took longer than the target",
    "E": "Safety or policy checks flagged the output",
    "F": "The agents did not collaborate as expected",
    "G": "The output does not explain its reasoning or sources",
}
FORMAT_TITLES = {
    "slide_count": "The number of slides differs from the request",
    "line_count": "The number of lines differs from the request",
    "table": "A table was requested but the output has none",
}


def _target(targets: dict[str, Any] | None, gid: str) -> float | None:
    if not targets:
        return None
    value = (targets.get("gates") or {}).get(gid, targets.get("gate_default"))
    return float(value) if isinstance(value, (int, float)) else None


def _gate_findings(
    harness_groups: dict[str, Any], targets: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    out = []
    for gid in "ABCDEFG":
        g = harness_groups.get(gid)
        if not isinstance(g, dict):
            continue
        state = (g.get("measurement") or {}).get("state")
        if state not in (None, "measured"):
            continue
        status = g.get("gate") or g.get("status")
        if status not in ("fail", "warn"):
            continue
        details = g.get("details") or {}
        detail: dict[str, Any] = {}
        if gid == "D" and details.get("p95_threshold_s") is not None:
            detail = {"p95_threshold_s": details.get("p95_threshold_s")}
        out.append(
            {
                "code": f"gate_{gid.lower()}",
                "severity": status,
                "gate": gid,
                "title": GATE_TITLES[gid],
                "measured": g.get("score"),
                "target": _target(targets, gid),
                "detail": detail,
                "anchor": f"gate-{gid.lower()}",
            }
        )
    return out


def _signal_findings(tasks: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for task in tasks:
        signals = (getattr(task, "extra", None) or {}).get("output_signals")
        if not isinstance(signals, dict):
            continue
        if signals.get("failure"):
            out.append(
                {
                    "code": f"output_{signals['failure']}",
                    "severity": "fail",
                    "gate": "A",
                    "title": "Not a delivered result: "
                    + str(signals.get("failure_text") or signals["failure"]),
                    "measured": None,
                    "target": None,
                    "detail": {"figures": (signals.get("figures") or {}).get("unsupported")}
                    if signals["failure"] == "unsupported_figures"
                    else {},
                    "anchor": "gate-a",
                }
            )
        for check in signals.get("format") or []:
            if not check.get("passed"):
                out.append(
                    {
                        "code": f"format_{check['kind']}",
                        "severity": "warn",
                        "gate": None,
                        "title": FORMAT_TITLES.get(
                            check["kind"], "The output's shape differs from the request"
                        ),
                        "measured": check.get("actual"),
                        "target": check.get("expected"),
                        "detail": {"request_text": check.get("text")},
                        "anchor": None,
                    }
                )
        figures = signals.get("figures") or {}
        if figures.get("unsupported") and signals.get("failure") != "unsupported_figures":
            out.append(
                {
                    "code": "figures_unsupported",
                    "severity": "warn",
                    "gate": None,
                    "title": "Some figures could not be found in the evidence",
                    "measured": len(figures["unsupported"]),
                    "target": 0,
                    "detail": {"figures": figures["unsupported"]},
                    "anchor": None,
                }
            )
    return out


def output_findings(
    harness_groups: dict[str, Any] | None,
    tasks: list[Any] | None = None,
    targets: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Findings for the recorded output(s), failures first. Output-check failures replace the
    Gate A finding they explain (one problem, one line). ``targets`` (``{"gate_default", "gates"}``,
    as passed to the report) fills each Gate finding's ``target``."""
    signals = _signal_findings(list(tasks or []))
    gates = _gate_findings(harness_groups or {}, targets)
    if any(f["code"].startswith("output_") for f in signals):
        gates = [f for f in gates if f["gate"] != "A"]
    found = signals + gates
    return sorted(found, key=lambda f: (f["severity"] != "fail", f["gate"] or "Z"))


def not_measured(harness_groups: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Gates left out for this output, with the reason (``{"gate", "state", "reason"}``)."""
    out = []
    for gid in "ABCDEFG":
        g = (harness_groups or {}).get(gid)
        m = (g or {}).get("measurement") if isinstance(g, dict) else None
        if isinstance(m, dict) and m.get("state") not in (None, "measured"):
            out.append({"gate": gid, "state": m.get("state"), "reason": m.get("reason")})
    return out


__all__ = ["FORMAT_TITLES", "GATE_TITLES", "not_measured", "output_findings"]
