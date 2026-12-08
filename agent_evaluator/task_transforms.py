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
    old = extra.get("sla") if isinstance(extra.get("sla"), dict) else {}
    seconds = getattr(task, "execution_time", None) or old.get("execution_time_s") or 0.0
    tokens = getattr(task, "tokens_used", None) or {}
    if isinstance(tokens, dict):
        total_tokens = tokens.get("input", 0) + tokens.get("output", 0)
    else:
        total_tokens = tokens or 0
    extra["sla"] = eval_sla(float(seconds), total_tokens, old.get("cost_usd"),
                            SLAConfig(sla_class=sla_class))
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


__all__ = ["UNKNOWN_PRICING", "with_outcome", "with_pricing", "with_scoring_text", "with_sla_class"]
