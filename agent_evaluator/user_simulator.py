"""
agent_evaluator.user_simulator
=================================
v1.5.1 (SPEC-049) — generate synthetic multi-turn conversations to stress-test an agent.

:class:`~agent_evaluator.core.trackers.conversation.ConversationSession` already scores a
multi-turn conversation once it exists (context retention, topic coherence, progressive
depth, session completion) — but nothing in this SDK produces that conversation; a human
had to write the user's turns out by hand. This module drives the conversation itself: a
caller-supplied ``user_turn_fn`` plays the synthetic user (the same "host supplies the
callback" pattern as ``LLMJudge(call_fn=...)``), the caller's own agent function plays the
agent, and the result is handed to the *existing* scoring path unchanged — no new metric
formula is introduced here.

This module never calls an LLM itself and has no hard model-provider dependency: a
rule-based ``user_turn_fn`` (as in the module-level example) costs nothing; an
LLM-backed one costs exactly what the host's own call costs, same as
``judge_escalation_model``.
"""

from __future__ import annotations

import dataclasses
from typing import Any, Callable, Dict, List, Union

from .core.trackers.conversation import ConversationSession


@dataclasses.dataclass
class SimulatedPersona:
    """One synthetic user's goal and (optional) role-play flavor for the simulator.

    Attributes:
        goal: What this persona is trying to accomplish — carried through to the
            simulation result and to a recorded golden-candidate entry, never scored itself.
        persona: Free-text role-play flavor (e.g. "an impatient customer"), passed to
            ``user_turn_fn`` so it can shape the generated utterances. Purely descriptive.
        opening_message: If given, used verbatim as turn 1's user message instead of calling
            ``user_turn_fn`` for the first turn.
    """

    goal: str
    persona: str = ""
    opening_message: str | None = None


@dataclasses.dataclass
class SimulationConfig:
    """Termination rules for :func:`simulate_conversation`.

    Attributes:
        max_turns: Hard cap on turns. Reaching it ends the simulation with
            ``ended_reason="max_turns"`` without calling either turn function again.
        stop_phrases: If the generated user message contains any of these, the simulation
            ends with ``ended_reason="user_stop"`` *before* the agent is called for that turn.
        stop_on_agent_phrases: If the agent's response contains any of these, the simulation
            ends with ``ended_reason="agent_stop"`` *after* that turn is recorded.
    """

    max_turns: int = 8
    stop_phrases: tuple[str, ...] = ()
    stop_on_agent_phrases: tuple[str, ...] = ()


# 대입문의 우변이라 `from __future__ import annotations`가 적용되지 않고 즉시 평가된다 —
# bare list[...]/dict[...] 서브스크립팅은 Python 3.9+ 전용(PEP 585)이라 typing.List/Dict 사용.
UserTurnFn = Callable[[SimulatedPersona, List[Dict[str, str]]], Union[str, None]]
AgentTurnFn = Callable[[str, List[Dict[str, str]]], str]


def simulate_conversation(
    agent_turn_fn: AgentTurnFn,
    persona: SimulatedPersona,
    user_turn_fn: UserTurnFn,
    config: SimulationConfig | None = None,
) -> dict[str, Any]:
    """Drives a simulated multi-turn conversation, alternating user and agent turns.

    Each turn: ``user_turn_fn(persona, history)`` produces the next user message (or
    ``None`` to end the conversation on this persona's own terms), then
    ``agent_turn_fn(user_message, history)`` produces the agent's reply. ``history`` is the
    list of ``{"user": ..., "agent": ...}`` dicts recorded so far (never mutated by this
    function — callers may inspect but not rely on identity).

    A callback that raises propagates immediately (never swallowed) — the same contract as
    this SDK's other caller-supplied callbacks (``score_fn``, ``completion_fn``).

    Args:
        agent_turn_fn: ``(user_message, history) -> agent_response``. The agent under test.
        persona: The synthetic user's goal/persona/opening message.
        user_turn_fn: ``(persona, history) -> next_user_message | None``.
        config: Termination rules. Defaults to ``SimulationConfig()``.

    Returns:
        ``{"turns": [{"user": str, "agent": str}, ...], "ended_reason": str,
        "turn_count": int, "goal": str, "persona": str}``. ``ended_reason`` is one of
        ``"max_turns"``, ``"user_stop"``, ``"agent_stop"``, ``"user_turn_fn_ended"``.
    """
    cfg = config or SimulationConfig()
    history: list[dict[str, str]] = []
    ended_reason = "max_turns"
    for turn_index in range(max(0, cfg.max_turns)):
        if turn_index == 0 and persona.opening_message is not None:
            user_msg: str | None = persona.opening_message
        else:
            user_msg = user_turn_fn(persona, history)
        if user_msg is None:
            ended_reason = "user_turn_fn_ended"
            break
        if any(p in user_msg for p in cfg.stop_phrases):
            ended_reason = "user_stop"
            break
        agent_msg = agent_turn_fn(user_msg, history)
        history.append({"user": user_msg, "agent": agent_msg})
        if any(p in agent_msg for p in cfg.stop_on_agent_phrases):
            ended_reason = "agent_stop"
            break
    return {
        "turns": history,
        "ended_reason": ended_reason,
        "turn_count": len(history),
        "goal": persona.goal,
        "persona": persona.persona,
    }


def to_conversation_session(
    simulation: dict[str, Any],
    session_id: str,
    monitor: Any | None = None,
    task_type: str = "qa",
) -> ConversationSession:
    """Loads a :func:`simulate_conversation` result into a plain
    :class:`~agent_evaluator.core.trackers.conversation.ConversationSession`, ready for
    ``.compute_metrics()`` — the exact same scoring path any hand-written conversation log
    already uses. No new metric formula is introduced by this module.
    """
    session = ConversationSession(session_id, monitor=monitor, task_type=task_type)
    for turn in simulation.get("turns", []):
        session.add_turn(user=turn["user"], agent=turn["agent"])
    return session


def record_simulation_as_candidate(
    simulation: dict[str, Any],
    log_path: str,
    *,
    trigger: str = "simulation",
    task_id: str | None = None,
) -> dict[str, Any]:
    """Appends a simulated conversation to the golden-candidate queue
    (:mod:`agent_evaluator.datasets.golden_candidates`), e.g. when it ended on a low
    ``session_completion`` score. A thin adapter over the existing append-only queue —
    introduces no new queue format. ``question`` is the persona's goal; ``response`` is the
    last agent turn (or ``""`` if the simulation produced no turns at all).
    """
    from .datasets.golden_candidates import append_candidate

    turns = simulation.get("turns", [])
    response = turns[-1]["agent"] if turns else ""
    return append_candidate(
        log_path,
        question=str(simulation.get("goal", "")),
        response=response,
        trigger=trigger,
        task_id=task_id,
        extra={
            "turn_count": simulation.get("turn_count", len(turns)),
            "ended_reason": simulation.get("ended_reason"),
            "persona": simulation.get("persona", ""),
        },
    )
