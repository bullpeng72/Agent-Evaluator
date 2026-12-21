"""
``agent-eval status`` — one-screen summary of a project's ``.aoo/`` state.

A project accumulates several independent ``.aoo/*`` files over time (targets,
an external reference, the deploy-decision ledger, improvement experiments,
team scope claims) — each managed by its own CLI group (``target``,
``benchmark``, ``decisions``, ``experiment``, ``claims``). There was no single
place to see "what's pinned, what's pending" without running each of those
``show``/``list`` commands separately. This command only reads and folds
existing files via each module's own loader — no new state, no new scoring.

Harness Autopilot's own state (tasks/team/approvals under the same ``.aoo/``
directory) is deliberately not read here — ``cli/main.py`` does not import the
``autopilot`` module directly (see the CLI-plugin-loader comment above
``main()``); use ``agent-eval autopilot doctor`` / the Autopilot ops page for
that.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from agent_evaluator.cli._utils import ColoredHelpFormatter, _supports_color

_USE_COLOR = _supports_color()
_G, _Y, _D, _B, _R = (
    ("\033[32m", "\033[33m", "\033[2m", "\033[1m", "\033[0m")
    if _USE_COLOR else ("", "", "", "", "")
)


def build_status_subparser(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    p = sub.add_parser(
        "status",
        help="One-screen summary of this project's .aoo/ state (targets, decisions, "
             "experiments, claims, reference)",
        description=(
            "Reads .aoo/{targets,reference,decisions,experiments,claims}.* via each "
            "command group's own loader and prints one summary — no new state, no new "
            "scoring. For Harness Autopilot's task/approval state, use "
            "`agent-eval autopilot doctor` instead."
        ),
        epilog=(
            f"{_B}Examples:{_R}\n"
            f"  {_G}agent-eval status{_R}\n"
            f"  {_G}agent-eval status --root ./my-project{_R}\n"
            f"  {_G}agent-eval status --json{_R}\n"
        ),
        formatter_class=ColoredHelpFormatter,
    )
    p.add_argument("--root", default=".", metavar="DIR",
                   help="Project root containing .aoo/ (default: current directory)")
    p.add_argument("--json", action="store_true", dest="as_json",
                   help="Emit the summary as JSON instead of the human-readable view")


def _collect(root: Path) -> dict[str, Any]:
    aoo = root / ".aoo"
    out: dict[str, Any] = {"root": str(root), "aoo_dir": str(aoo), "aoo_exists": aoo.is_dir()}

    from agent_evaluator.utils.targets import load_targets
    out["targets"] = load_targets(aoo / "targets.json")

    from agent_evaluator.utils.reference import load_reference
    out["reference"] = load_reference(aoo / "reference.json")

    decisions_path = aoo / "decisions.jsonl"
    if decisions_path.is_file():
        from agent_evaluator.rca.decision_ledger import load_decisions, summarize_decisions
        out["decisions"] = summarize_decisions(load_decisions(decisions_path))
    else:
        out["decisions"] = None

    experiments_path = aoo / "experiments.jsonl"
    if experiments_path.is_file():
        from agent_evaluator.rca.experiments import load_experiments
        all_exp = load_experiments(experiments_path)
        out["experiments"] = {
            "n_total": len(all_exp),
            "n_open": sum(1 for e in all_exp if e.get("status") == "open"),
        }
    else:
        out["experiments"] = None

    claims_path = aoo / "claims.jsonl"
    if claims_path.is_file():
        from agent_evaluator.gates.team_concurrency import load_active_claims
        active = load_active_claims(claims_path)
        out["claims"] = {
            "n_active": len(active),
            "developers": sorted({str(c["developer"]) for c in active if c.get("developer")}),
        }
    else:
        out["claims"] = None

    return out


def _line(label: str, value: str) -> str:
    return f"  {_D}{label}{_R}  {value}"


def _render(data: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append(f"{_B}.aoo/ status{_R} — {data['root']}")
    if not data["aoo_exists"]:
        lines.append(f"  {_Y}No .aoo/ directory here yet{_R} "
                      f"(nothing has been pinned with `target set` / `benchmark set` / "
                      f"`autopilot install`).")
        return "\n".join(lines)
    lines.append("")

    t = data["targets"]
    if t:
        parts = []
        if t.get("gates"):
            parts.append("gates: " + ", ".join(f"{k}≥{v}" for k, v in sorted(t["gates"].items())))
        if t.get("gate_default") is not None:
            parts.append(f"default≥{t['gate_default']}")
        if t.get("tcr_pct") is not None:
            parts.append(f"TCR≥{t['tcr_pct']}%")
        if t.get("accuracy_pct") is not None:
            parts.append(f"accuracy≥{t['accuracy_pct']}%")
        lines.append(_line("target     ", "; ".join(parts) if parts else "(set, no fields)"))
    else:
        lines.append(_line("target     ", f"{_D}not set — `agent-eval target set ...`{_R}"))

    r = data["reference"]
    if r:
        lines.append(_line("benchmark  ", r.get("label") or r.get("source") or "(set, unlabeled)"))
    else:
        lines.append(_line("benchmark  ", f"{_D}not set — `agent-eval benchmark set ...`{_R}"))

    d = data["decisions"]
    if d:
        pend = d.get("n_pending", 0)
        pend_s = f"{_Y}{pend} pending{_R}" if pend else f"{_G}0 pending{_R}"
        lines.append(_line("decisions  ",
                            f"{d.get('n_gate_runs', 0)} gate run(s), "
                            f"{d.get('n_outcomes', 0)} decided, {pend_s}"))
    else:
        lines.append(_line(
            "decisions  ",
            f"{_D}no ledger yet — "
            f"`agent-eval gate ... --decision-log .aoo/decisions.jsonl`{_R}",
        ))

    e = data["experiments"]
    if e:
        lines.append(_line("experiments",
                            f"{e['n_total']} total, {e['n_open']} open"))
    else:
        lines.append(_line(
            "experiments",
            f"{_D}none registered — `agent-eval experiment register ...`{_R}",
        ))

    c = data["claims"]
    if c:
        who = ", ".join(c["developers"]) if c["developers"] else "—"
        status = f"{c['n_active']} active ({who})" if c["n_active"] else "0 active"
        lines.append(_line("claims     ", status))
    else:
        lines.append(_line("claims     ", f"{_D}none — `agent-eval claims add ...`{_R}"))

    return "\n".join(lines)


def cmd_status(args: argparse.Namespace) -> int:
    root = Path(getattr(args, "root", ".") or ".").resolve()
    data = _collect(root)
    if getattr(args, "as_json", False):
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    else:
        print(_render(data))
    return 0
