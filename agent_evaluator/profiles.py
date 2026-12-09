"""
agent_evaluator.profiles
==========================
v1.2 — evaluation profiles: what "good" means depends on what the agent produces.

One fixed rule set scored a code generator's output on prose explanations (Gate G = 0), a
local-model pipeline on a 5-second latency target, and a chat reply like a report. A profile
says which Gates apply to a kind of output, which LLM-judge criteria fit it, its SLA class and
how Gate A counts completion:

=============  ===========================================  =================  ==============
profile        not applicable                               judge criteria     SLA class
=============  ===========================================  =================  ==============
qa             —                                            —                  single_call
document       —                                            explainability     multi_call
code           G (no prose to explain)                      —                  single_call
structured     G (JSON / tables)                            —                  single_call
message        G (short messages)                           —                  single_call
review         —                                            explainability     single_call
rag            —                                            —                  single_call
tool_use       —                                            —                  multi_call
multi_agent    —                                            —                  long_running
legacy         — (v1.1.x Gate A: legacy TCR)                —                  —
=============  ===========================================  =================  ==============

Use one with ``PerformanceMonitor(profile="document")``, let the monitor pick from the recorded
tasks with ``profile="auto"`` (:func:`detect_profile`), or define your own with
:func:`register_profile`. Explicit monitor arguments always win over the profile.

Example::

    from agent_evaluator.profiles import EvalProfile, register_profile

    register_profile(EvalProfile(
        name="sql", description="Text-to-SQL", not_applicable_gates={"G": "SQL output"},
        sla_class="single_call",
    ))
    monitor = PerformanceMonitor(profile="sql")
"""
from __future__ import annotations

import dataclasses
import json
import re
import threading
from collections import Counter
from typing import Any


@dataclasses.dataclass(frozen=True)
class EvalProfile:
    """What applies when evaluating one kind of agent output.

    Args:
        name: Profile name.
        description: One line, shown in reports.
        not_applicable_gates: ``{gate_id: reason}`` — Gates that do not apply.
        judge_criteria: Extra LLM-judge criteria used when the monitor enables the judge and
            names none (e.g. ``["explainability"]``, blended into Gate G).
        sla_class: Suggested ``SLAConfig(sla_class=...)`` — see :meth:`sla`.
        gate_a_tcr_mode: ``"verified"`` / ``"legacy"`` — None keeps the monitor's.
    """

    name: str
    description: str = ""
    not_applicable_gates: dict[str, str] = dataclasses.field(default_factory=dict)
    judge_criteria: tuple[str, ...] = ()
    sla_class: str | None = None
    gate_a_tcr_mode: str | None = None

    def sla(self, **overrides: Any) -> Any:
        """An ``SLAConfig`` with this profile's SLA class (``overrides`` passed through)."""
        from agent_evaluator.gates.gate_d_performance.configs import SLAConfig

        return SLAConfig(sla_class=self.sla_class, **overrides)


_BUILTIN = (
    EvalProfile("qa", "Question answering — short factual answers", sla_class="single_call"),
    EvalProfile("document", "Reports, plans, memos — long prose",
                judge_criteria=("explainability",), sla_class="multi_call"),
    EvalProfile("code", "Code generation", sla_class="single_call",
                not_applicable_gates={"G": "code output — explanations in prose are not expected"}),
    EvalProfile("structured", "JSON / tables / extracted fields", sla_class="single_call",
                not_applicable_gates={"G": "structured output — no prose to explain"}),
    EvalProfile("deck", "Slide decks (HTML <section> slides)", judge_criteria=(),
                sla_class="multi_call",
                not_applicable_gates={"G": "slide deck — slides carry no reasoning sentences"}),
    EvalProfile("message", "Short messages and replies", sla_class="single_call",
                not_applicable_gates={"G": "short messages — no reasoning expected"}),
    EvalProfile("review", "Reviews and assessments with a verdict",
                judge_criteria=("explainability",), sla_class="single_call"),
    EvalProfile("rag", "Answers grounded in retrieved context", sla_class="single_call"),
    EvalProfile("tool_use", "Agents that call tools", sla_class="multi_call"),
    EvalProfile("multi_agent", "Several agents working together", sla_class="long_running"),
    EvalProfile("legacy", "v1.1.x scoring (legacy Gate A TCR)", gate_a_tcr_mode="legacy"),
)
_PROFILES: dict[str, EvalProfile] = {p.name: p for p in _BUILTIN}
_LOCK = threading.Lock()


def register_profile(profile: EvalProfile, replace: bool = False) -> None:
    """Add (or replace) an evaluation profile.

    Raises:
        ValueError: The name is taken and ``replace`` is False, or the name is ``"auto"``.
    """
    if profile.name == "auto":
        raise ValueError('"auto" is reserved for profile detection')
    with _LOCK:
        if profile.name in _PROFILES and not replace:
            raise ValueError(f"profile {profile.name!r} is already registered (replace=True)")
        _PROFILES[profile.name] = profile


def get_profile(name: str) -> EvalProfile:
    """The registered profile ``name``.

    Raises:
        KeyError: No such profile (the message lists the known ones).
    """
    try:
        return _PROFILES[name]
    except KeyError:
        raise KeyError(f"unknown evaluation profile {name!r}; known: {sorted(_PROFILES)}") from None


def profiles() -> list[EvalProfile]:
    """All registered profiles."""
    with _LOCK:
        return list(_PROFILES.values())


def resolve_profile(profile: str | EvalProfile | None) -> EvalProfile | None:
    """A profile from a name or instance (None and ``"auto"`` → None — detected later)."""
    if profile is None or profile == "auto":
        return None
    if isinstance(profile, EvalProfile):
        return profile
    return get_profile(str(profile))


# ---------------------------------------------------------------------------
# detection
# ---------------------------------------------------------------------------

_RE_FENCE = re.compile(r"```.*?(?:```|\Z)", re.DOTALL)
_RE_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+\S", re.MULTILINE)
_RE_TABLE_LINE = re.compile(r"^\s*\|.*\|\s*$", re.MULTILINE)
# v1.5.0: with_subject(kind=...) → built-in profile
_PROFILE_BY_KIND = {
    "code": "code", "diff": "code", "deck": "deck", "table": "structured", "message": "message",
    "document": "document", "email": "document", "text": "document", "review": "review",
}

_DETECT_ORDER = ("deck", "multi_agent", "tool_use", "rag", "code", "structured", "review",
                 "document", "message", "qa")


def _looks_json(text: str) -> bool:
    t = text.strip()
    if t.startswith("```"):
        t = re.sub(r"^```\w*\n?|```$", "", t).strip()
    if not t or t[0] not in "[{":
        return False
    try:
        json.loads(t)
        return True
    except ValueError:
        return False


def detect_task_kind(task: Any) -> str:
    """The built-in profile that fits one task best (heuristic, deterministic)."""
    extra = getattr(task, "extra", None) or {}
    interactions = (
        getattr(task, "agent_interactions", None) or extra.get("agent_interactions") or []
    )
    agents: set[str] = set()
    for i in interactions if isinstance(interactions, list) else []:
        if isinstance(i, dict):
            for k in ("from_agent", "to_agent", "agent", "source", "target"):
                if i.get(k):
                    agents.add(str(i[k]))
    if len(agents) >= 2:
        return "multi_agent"
    # v1.5.0: the host said what the output is (task_transforms.with_subject(kind=...)) — that beats
    # the guesses below (evidence alone made every grounded output "rag")
    subject = extra.get("subject") if isinstance(extra, dict) else None
    declared = (_PROFILE_BY_KIND.get(str(subject.get("kind") or ""))
                if isinstance(subject, dict) else None)
    if declared:
        return declared
    if getattr(task, "tool_calls", None):
        return "tool_use"
    if str(getattr(task, "context", None) or extra.get("context") or "").strip():
        return "rag"
    text = str(getattr(task, "response", None) or "")
    from agent_evaluator import output_signals as _sig  # noqa: PLC0415

    _sig_raw = extra.get("output_signals") if isinstance(extra, dict) else None
    signals: dict[str, Any] = _sig_raw if isinstance(_sig_raw, dict) else {}
    if signals.get("kind") == "deck" or _sig.slide_count(text) >= 2:
        return "deck"  # v1.3.0
    raw_chars = extra.get("raw_response_chars") if isinstance(extra, dict) else None
    if signals.get("kind") == "markup" and raw_chars and len(text) / raw_chars < 0.35:
        return "structured"  # v1.3.0: markup-heavy HTML (scored on its visible text)
    visible = len(re.sub(r"\s+", "", text))
    if not visible:
        return "qa"
    code = sum(len(re.sub(r"\s+", "", m)) for m in _RE_FENCE.findall(text))
    if code / visible >= 0.5:
        return "code"
    table = sum(len(re.sub(r"\s+", "", m)) for m in _RE_TABLE_LINE.findall(text))
    if _looks_json(text) or table / visible >= 0.5:
        return "structured"
    if len(text) >= 800 and (len(_RE_HEADING.findall(text)) >= 2 or text.count("\n\n") >= 4):
        return "document"
    if len(text) < 160:
        return "message"
    return "qa"


def detect_profile(tasks: list[Any]) -> EvalProfile:
    """The built-in profile most of ``tasks`` fit (ties → the more specific one).

    Example:
        >>> detect_profile([]).name
        'qa'
    """
    if not tasks:
        return _PROFILES["qa"]
    votes = Counter(detect_task_kind(t) for t in tasks)
    best = max(votes.values())
    name = next(k for k in _DETECT_ORDER if votes.get(k) == best)
    return _PROFILES[name]
