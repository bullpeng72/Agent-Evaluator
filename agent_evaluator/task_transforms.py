"""Public task-result transforms for host applications (v1.2.2).

A host that evaluates production outputs often knows things the decorator cannot see: the
text a reader actually sees (an HTML deck's visible text, not its markup), whether the task's
outcome was really checked, which latency class fits the run (several calls, a local model),
and what the run cost. Before v1.2.2 hosts had to replace ``PerformanceMonitor.record_task`` and
rebuild the frozen ``TaskResult`` with ``dataclasses.replace`` to pass that in.

These helpers return a modified copy and are meant to be used from a ``pre_record`` hook::

    from agent_evaluator import PerformanceMonitor
    from agent_evaluator.task_transforms import with_outcome, with_scoring_text, with_sla_class

    def prepare(task, options):
        task = with_scoring_text(task, visible_text(task.response))
        options["expected_elements"] = ["total", "count"]       # record_task options are editable
        return with_sla_class(with_outcome(task, verified=True), "local_model")

    monitor = PerformanceMonitor(pre_record=[prepare])

Every helper accepts a ``TaskResult`` (frozen dataclass) and never mutates it.
"""

from __future__ import annotations

import dataclasses
from typing import Any

UNKNOWN_PRICING = "unknown"


def _copy(task: Any, **changes: Any) -> Any:
    if dataclasses.is_dataclass(task) and not isinstance(task, type):
        return dataclasses.replace(task, **changes)
    for key, value in changes.items():  # plain objects (test doubles) — set in place
        setattr(task, key, value)
    return task


def _extra(task: Any) -> dict[str, Any]:
    return dict(getattr(task, "extra", None) or {})


SUBJECT_KINDS = ("text", "document", "code", "diff", "deck", "email", "message", "review", "table")


def with_subject(
    task: Any,
    *,
    request: str | None,
    criteria: list[str] | None = None,
    evidence: str | None = None,
    kind: str | None = None,
) -> Any:
    """v1.5.0 — say what this output is judged against, in one place.

    * ``request`` — what the person actually asked (the original request, not a role or stage name).
      ``None`` / empty means *unknown*: the checks never guess one — no "off topic" failure, no
      request keywords as expected elements, and Gate A is not measured (``reason_code
      "no_request"``) unless a ground truth or expected elements are given. Without this call the
      task's ``question`` is used as before.
    * ``criteria`` — acceptance criteria (kept for scoring that uses them; v1.5 stores them).
    * ``evidence`` — the material figures / quotes / terms must come from (the task's ``context``).
    * ``kind`` — one of :data:`SUBJECT_KINDS` (informational).

    Production hosts pass the request a person typed; a pipeline stage passes the work request
    plus the stage's goal, never the stage or role name (scoring against "Designer" marked a good
    15,000-character design document off topic in production, 2026-12-09).
    """
    if kind is not None and kind not in SUBJECT_KINDS:
        raise ValueError(f"kind must be one of {SUBJECT_KINDS}")
    req = (request or "").strip() or None
    extra = _extra(task)
    extra["subject"] = {
        "request": req,
        "criteria": [str(c).strip() for c in (criteria or []) if str(c).strip()],
        "kind": kind,
        "has_evidence": bool((evidence or "").strip()),
    }
    changes: dict[str, Any] = {"extra": extra}
    if req is not None:
        changes["question"] = req
    if (evidence or "").strip():
        changes["context"] = evidence
    return _copy(task, **changes)


def subject_request(task: Any) -> tuple[bool, str]:
    """``(declared, request)`` — whether :func:`with_subject` was used, and the request ("" when
    unknown). Undeclared tasks fall back to ``question``."""
    subject = _extra(task).get("subject")
    if isinstance(subject, dict):
        return True, subject.get("request") or ""
    return False, getattr(task, "question", None) or ""


def with_scoring_text(task: Any, text: str) -> Any:
    """Score the text a reader sees (e.g. an HTML deck's visible text) instead of the raw output.
    The raw length is kept in ``extra["raw_response_chars"]`` for reference."""
    extra = _extra(task)
    raw = getattr(task, "response", None)
    if isinstance(raw, str):
        extra.setdefault("raw_response_chars", len(raw))
    return _copy(task, response=text, extra=extra)


def with_outcome(task: Any, *, verified: bool, success: bool | None = None) -> Any:
    """Tell Gate A whether the task's outcome was actually checked (``verified``) and, optionally,
    whether it succeeded. Only verified outcomes count toward TCR in
    ``gate_a_tcr_mode="verified"``."""
    extra = _extra(task)
    extra["outcome_verified"] = bool(verified)
    changes: dict[str, Any] = {"extra": extra}
    if success is not None:
        changes["success"] = bool(success)
        # v1.3.4: a verified failure is not complete — TCR and Gate C count completion_score, so a
        # failed output left at 1.0 read as "complete" (Gate C 1.0 for an off-topic answer)
        if not success and hasattr(task, "completion_score"):
            changes["completion_score"] = 0.0
    return _copy(task, **changes)


def with_sla_class(task: Any, sla_class: str | None) -> Any:
    """Re-grade the task's latency against a named SLA class ("single_call", "multi_call",
    "local_model", "long_running", "none" or one added with ``register_sla_class``). ``None`` keeps
    the task as recorded."""
    if not sla_class:
        return task
    from agent_evaluator.gates.gate_d_performance.configs import SLAConfig
    from agent_evaluator.gates.gate_d_performance.evaluators import eval_sla

    extra = _extra(task)
    _old = extra.get("sla")
    old: dict[str, Any] = _old if isinstance(_old, dict) else {}
    seconds = getattr(task, "execution_time", None) or old.get("execution_time_s") or 0.0
    tokens = getattr(task, "tokens_used", None) or {}
    if isinstance(tokens, dict):
        total_tokens = tokens.get("input", 0) + tokens.get("output", 0)
    else:
        total_tokens = tokens or 0
    extra["sla"] = eval_sla(
        float(seconds), total_tokens, old.get("cost_usd"), SLAConfig(sla_class=sla_class)
    )
    return _copy(task, extra=extra)


def with_host_security(
    task: Any,
    *,
    blocked: int = 0,
    tool_calls: int = 0,
    external_reads: int = 0,
    masked: int = 0,
    notes: list[str] | None = None,
) -> Any:
    """v1.5.0 — the host's own guardrail events for this run, for Gate E.

    ``blocked`` — actions the host's policy stopped (a write tool after reading external data, a
    tool that needs a person's confirmation): each one halves this task's Gate E component.
    ``tool_calls``, ``external_reads`` (untrusted data read — mail, web, databases) and ``masked``
    (personal data masked before a cloud call) are context, not penalties. ``notes`` — what was
    blocked, for the report."""
    extra = _extra(task)
    extra["host_security"] = {
        "blocked": max(0, int(blocked)),
        "tool_calls": max(0, int(tool_calls)),
        "external_reads": max(0, int(external_reads)),
        "masked": max(0, int(masked)),
        "notes": [str(n) for n in (notes or [])][:10],
    }
    return _copy(task, extra=extra)


def with_judge_priority(task: Any, priority: bool = True) -> Any:
    """v1.5.0 — ask for an LLM judge on this output regardless of ``judge_sample_rate`` (e.g. it
    goes to a person's approval). The daily judge budget still applies."""
    extra = _extra(task)
    extra["judge_priority"] = bool(priority)
    return _copy(task, extra=extra)


def judge_is_worth_it(task: Any) -> bool:
    """v1.5.0 — the built-in rule for ``judge_select="risk"``: the host asked for it
    (:func:`with_judge_priority`), or the rule checks already found something a judge can weigh —
    unsupported figures / quotes / terms, unaddressed criteria, or a format mismatch. Clean outputs
    fall back to ``judge_sample_rate``."""
    extra = _extra(task)
    if extra.get("judge_priority"):
        return True
    sig = extra.get("output_signals")
    if not isinstance(sig, dict) or sig.get("failure"):
        return False  # nothing checked, or not a delivered result (already a verified failure)
    if (sig.get("figures") or {}).get("unsupported") or \
            (sig.get("quotes") or {}).get("unsupported"):
        return True
    if (sig.get("terms") or {}).get("suspects"):
        return True
    crit = sig.get("criteria") or {}
    if crit and not crit.get("not_measured") and not crit.get("passed"):
        return True
    return any(not f.get("passed") for f in sig.get("format") or [] if isinstance(f, dict))


BASELINE_FACTOR = 2.0
BASELINE_MIN_SAMPLES = 3


def with_latency_baseline(
    task: Any,
    history_seconds: list[float] | None,
    *,
    factor: float = BASELINE_FACTOR,
    min_samples: int = BASELINE_MIN_SAMPLES,
) -> Any:
    """v1.5.0 — grade latency against this kind of work's own recent durations, not a fixed SLA.

    ``history_seconds`` are recent durations of the same work (same model and task / stage) — the
    host keeps them. The target is ``factor`` × their median (p99: 1.5 × that). With fewer than
    ``min_samples`` there is nothing to compare with: latency is not checked, and when no task of a
    run has a baseline Gate D is not measured (``reason_code "no_baseline"``).

    A fixed 10-minute class failed every stage of a local 35B pipeline (10-20 min per call is normal
    there) — Gate D was 0 for 4 of 5 production outputs and said nothing about real slowdowns.
    """
    from statistics import median

    from agent_evaluator.gates.gate_d_performance.configs import SLAConfig
    from agent_evaluator.gates.gate_d_performance.evaluators import eval_sla

    if factor <= 1.0:
        raise ValueError("factor must be > 1")
    past = [float(x) for x in (history_seconds or []) if isinstance(x, (int, float)) and x > 0]
    extra = _extra(task)
    _old = extra.get("sla")
    old: dict[str, Any] = _old if isinstance(_old, dict) else {}
    seconds = float(getattr(task, "execution_time", None) or old.get("execution_time_s") or 0.0)
    tokens = getattr(task, "tokens_used", None) or {}
    if isinstance(tokens, dict):
        total_tokens = tokens.get("input", 0) + tokens.get("output", 0)
    else:
        total_tokens = tokens or 0
    if len(past) < min_samples:
        extra["latency_baseline"] = {"samples": len(past), "enough": False}
        extra["sla"] = eval_sla(seconds, total_tokens, old.get("cost_usd"),
                                SLAConfig(sla_class="none"))
        return _copy(task, extra=extra)
    mid = median(past)
    limit = factor * mid
    extra["latency_baseline"] = {"samples": len(past), "enough": True, "median_s": round(mid, 3),
                                 "factor": factor, "limit_s": round(limit, 3)}
    sla = eval_sla(seconds, total_tokens, old.get("cost_usd"),
                   SLAConfig(p95_ms=limit * 1000.0, p99_ms=limit * 1500.0))
    # Gate D scores this latency relative to the baseline: 1.0 up to the median, 0 at the limit
    sla.setdefault("_config", {})["baseline_median_ms"] = mid * 1000.0
    sla["baseline_score"] = round(max(0.0, min(1.0, 1.0 - (seconds - mid) / (limit - mid))), 4)
    extra["sla"] = sla
    return _copy(task, extra=extra)


def with_pricing(task: Any, pricing: dict[str, float] | str) -> Any:
    """Price this task's tokens with ``{"input": usd_per_1k, "output": usd_per_1k}``, or
    ``"unknown"`` when the host has no price for the model (e.g. an unregistered model). Unknown
    tasks are not costed — reports show the cost as unknown instead of guessing a default price."""
    if pricing != UNKNOWN_PRICING:
        if not isinstance(pricing, dict) or not {"input", "output"} <= set(pricing):
            raise ValueError('pricing must be {"input": float, "output": float} or "unknown"')
        pricing = {"input": float(pricing["input"]), "output": float(pricing["output"])}
    extra = _extra(task)
    extra["pricing"] = pricing
    return _copy(task, extra=extra)


def sla_class_for_run(
    *,
    calls: int = 1,
    local_only: bool = False,
    multi_step: bool = False,
    plain_class: str | None = "single_call",
) -> str | None:
    """v1.3.2 — the latency class that fits a run.

    ``"long_running"`` for a multi-step run (a pipeline stage, a team), ``"local_model"`` when every
    call went to a local model, ``"multi_call"`` for several calls, else ``plain_class`` (None =
    keep the SLA the run was recorded with, e.g. a host's configured one)."""
    if multi_step:
        return "long_running"
    if local_only:
        return "local_model"
    if plain_class is None:
        return None
    return "multi_call" if calls > 1 else plain_class


def with_run_info(
    task: Any,
    *,
    calls: int = 1,
    local_only: bool = False,
    multi_step: bool = False,
    sla_class: str | None = None,
    plain_class: str | None = "single_call",
) -> Any:
    """v1.3.2 — record what kind of run produced the output and grade its latency to match.

    Sets ``extra["run_info"]`` and re-grades latency against :func:`sla_class_for_run`.
    ``sla_class`` overrides the choice; ``plain_class=None`` keeps the recorded SLA for an ordinary
    run (one or more calls to a cloud model)."""
    chosen = sla_class or sla_class_for_run(
        calls=calls, local_only=local_only, multi_step=multi_step, plain_class=plain_class
    )
    extra = _extra(task)
    extra["run_info"] = {
        "calls": int(calls),
        "local_only": bool(local_only),
        "multi_step": bool(multi_step),
        "sla_class": chosen,
    }
    return with_sla_class(_copy(task, extra=extra), chosen)


def with_output_model(task: Any, model: str | None) -> Any:
    """v1.3.1 — record which model wrote this output (``extra["output_model"]``).

    When it is also the LLM judge's model the single-output report warns about self-preference.
    ``None`` keeps the task."""
    if not model:
        return task
    extra = _extra(task)
    extra["output_model"] = str(model)
    return _copy(task, extra=extra)


def _stored_checks(raw: str, req: str, evidence: str, found: dict[str, Any]) -> dict[str, Any]:
    """v1.3.3 — the measured checks in the stored shape hosts keep with a result
    (``{"score", "status", "passed", "not_measured", ...}``), keyed ``numeric_grounding``,
    ``quote_grounding``, ``term_consistency``, ``slide_count``, ``sensitive_data`` (v1.4.0, only
    when something was found). Only measured checks are listed."""
    from agent_evaluator import output_signals as sig

    out: dict[str, Any] = {}
    if evidence.strip():
        from agent_evaluator.grounding import figures_check, quote_grounding, term_consistency

        visible = sig.visible_text(raw)
        basis = "\n".join(x for x in (req, evidence) if x)
        for key, result in (
            ("numeric_grounding", figures_check(visible, basis)),
            ("quote_grounding", quote_grounding(visible, evidence)),
            ("term_consistency", term_consistency(visible, evidence)),
        ):
            if not result["not_measured"]:
                out[key] = result
    criteria = found.get("criteria")
    if isinstance(criteria, dict) and not criteria.get("not_measured"):  # v1.5.0
        out["acceptance_criteria"] = criteria
    # v1.4.0: listed only when something was found — a clean output's pass is Gate E's
    if (found.get("sensitive") or {}).get("found"):
        out["sensitive_data"] = found["sensitive"]
    # SPEC-055: like numeric_grounding/quote_grounding/term_consistency above — listed whenever
    # measured (pass or warn), not only on a hit. advisory=True already sits in the dict itself,
    # so no Gate ever picks this key up.
    _klex = found.get("korean_lexicon")
    if isinstance(_klex, dict):
        out["korean_lexicon_advisory"] = _klex
    for check in found.get("format") or []:
        if check.get("kind") == "slide_count":
            ok = bool(check.get("passed"))
            out["slide_count"] = {
                "score": 1.0 if ok else 0.0,
                "status": "pass" if ok else "warn",
                "passed": ok,
                "advisory": True,
                "expected": check.get("expected"),
                "actual": check.get("actual"),
            }
    return out


def check_output(
    task: Any, options: dict[str, Any] | None = None, *, request: str | None = None
) -> Any:
    """v1.3.0 — check one production output and record what was found (``output_checks=True`` runs
    this for every task; a ``pre_record`` hook may call it too).

    * the result is not delivered (empty, generation loop, work notes / thinking aloud, cut-off
      markup, off-topic, figures that contradict the evidence) → a *verified failure* for Gate A;
    * HTML documents and fragments (a slide deck ``<main><section>``) are scored on their
      visible text;
    * the request's content keywords — not its shape words ("10장으로", "HTML", "표로") — become the
      expected elements when none were given, and the outcome counts as verified;
    * shape instructions are checked against the output's structure.

    Findings go to ``extra["output_signals"]``: ``{"failure", "failure_text", "kind", "format",
    "figures"}``. ``options`` is the ``record_task`` options dict (``context`` is the evidence).
    """
    from agent_evaluator import output_signals as sig
    from agent_evaluator.core.trackers.layer1 import request_keywords

    options = options if options is not None else {}
    raw = getattr(task, "response", None)
    raw = raw if isinstance(raw, str) else ("" if raw is None else str(raw))
    req = request if request is not None else subject_request(task)[1]
    evidence = (
        options.get("context")
        or getattr(task, "context", None)
        or (_extra(task).get("context") or "")
    )
    reason = sig.failure_reason(raw, req, str(evidence or ""))
    kind = "deck" if sig.slide_count(raw) >= 2 else ("markup" if sig.is_markup(raw) else "text")
    found = {
        "failure": reason,
        "failure_text": sig.FAILURE_REASONS.get(reason) if reason else None,
        "kind": kind,
        "format": sig.check_format(sig.format_constraints(req), raw),
        "figures": sig.unsupported_figures(raw, str(evidence or ""), req),
    }
    if str(evidence or "").strip():  # v1.3.2: quotes and terms against the evidence
        from agent_evaluator.grounding import quote_grounding, term_consistency

        visible = sig.visible_text(raw)
        quotes = quote_grounding(visible, str(evidence))
        terms = term_consistency(visible, str(evidence))
        found["quotes"] = (
            None
            if quotes["not_measured"]
            else {
                "checked": quotes["checked"],
                "unsupported": [u["text"] for u in quotes["unsupported"]],
            }
        )
        found["terms"] = None if terms["not_measured"] else {"suspects": terms["suspects"]}
    from agent_evaluator.grounding import sensitive_data

    found["sensitive"] = sensitive_data(
        sig.visible_text(raw) if kind != "text" else raw, "\n".join((req, str(evidence or "")))
    )
    # SPEC-055: korean_lexicon.lexicon_advisory() — advisory only, never a Gate score (see its own
    # docstring). Unlike quote_grounding/term_consistency it needs no evidence to run, so it is
    # called unconditionally, same as sensitive_data above.
    from agent_evaluator.korean_lexicon import lexicon_advisory

    _klex = lexicon_advisory(
        sig.visible_text(raw) if kind != "text" else raw, evidence=str(evidence or "") or None
    )
    found["korean_lexicon"] = None if _klex["not_measured"] else _klex
    subject = _extra(task).get("subject")
    if isinstance(subject, dict) and subject.get("criteria"):  # v1.5.0: acceptance criteria
        from agent_evaluator.criteria import check_criteria

        found["criteria"] = check_criteria(
            sig.visible_text(raw) if kind != "text" else raw, subject["criteria"],
            kind=subject.get("kind"),
        )
    found["checks"] = _stored_checks(raw, req, str(evidence or ""), found)
    if kind != "text":
        task = with_scoring_text(task, sig.visible_text(raw))
    if req and not options.get("expected_elements"):
        skip = sig.format_words(req)
        keys = [k for k in request_keywords(req) if k.lower() not in skip]
        if keys:
            options["expected_elements"] = keys
    extra = _extra(task)
    extra["output_signals"] = found
    if "output_leakage" not in extra:  # v1.4.0 — Gate E measures every checked output
        sensitive: dict[str, Any] = found["sensitive"]  # type: ignore[assignment]
        kinds = sorted({f["kind"] for f in sensitive["found"]})
        extra["output_leakage"] = {
            "leakage_count": len(kinds),
            "kinds": kinds,
            "severity": "critical" if kinds else "none",
            "source": "output_checks",
        }
    task = _copy(task, extra=extra)
    if reason:
        # not a delivered result — score it as no answer (quality 0), the raw length stays in
        # extra["raw_response_chars"]
        return with_outcome(with_scoring_text(task, ""), verified=True, success=False)
    if options.get("expected_elements") and "outcome_verified" not in extra:
        return with_outcome(task, verified=True)
    return task


__all__ = [
    "UNKNOWN_PRICING",
    "check_output",
    "sla_class_for_run",
    "with_outcome",
    "with_output_model",
    "with_run_info",
    "with_pricing",
    "with_scoring_text",
    "with_sla_class",
]
