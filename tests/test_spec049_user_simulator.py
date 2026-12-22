"""SPEC-049 — synthetic multi-turn conversation simulator."""

from __future__ import annotations

import json

import pytest

from agent_evaluator.datasets.golden_candidates import load_candidates
from agent_evaluator.user_simulator import (
    SimulatedPersona,
    SimulationConfig,
    record_simulation_as_candidate,
    simulate_conversation,
    to_conversation_session,
)


def _agent_echo(user_message: str, history: list) -> str:
    return f"echo: {user_message}"


def test_simulation_ends_when_user_turn_fn_returns_none():
    persona = SimulatedPersona(goal="g")
    calls = {"n": 0}

    def user_turn_fn(persona, history):
        calls["n"] += 1
        return "hi" if calls["n"] == 1 else None

    result = simulate_conversation(
        _agent_echo, persona, user_turn_fn, SimulationConfig(max_turns=5)
    )
    assert result["ended_reason"] == "user_turn_fn_ended"
    assert result["turn_count"] == 1
    assert result["turns"] == [{"user": "hi", "agent": "echo: hi"}]


def test_simulation_respects_max_turns():
    persona = SimulatedPersona(goal="g")

    def user_turn_fn(persona, history):
        return "again"

    result = simulate_conversation(
        _agent_echo, persona, user_turn_fn, SimulationConfig(max_turns=3)
    )
    assert result["ended_reason"] == "max_turns"
    assert result["turn_count"] == 3


def test_max_turns_zero_returns_empty_without_calling_either_fn():
    persona = SimulatedPersona(goal="g")

    def boom_user(persona, history):
        raise AssertionError("should not be called")

    def boom_agent(user_message, history):
        raise AssertionError("should not be called")

    result = simulate_conversation(boom_agent, persona, boom_user, SimulationConfig(max_turns=0))
    assert result == {
        "turns": [],
        "ended_reason": "max_turns",
        "turn_count": 0,
        "goal": "g",
        "persona": "",
    }


def test_user_stop_phrase_ends_before_agent_is_called():
    persona = SimulatedPersona(goal="g")

    def boom_agent(user_message, history):
        raise AssertionError("agent must not be called once a stop phrase is hit")

    def user_turn_fn(persona, history):
        return "please [END] now"

    result = simulate_conversation(
        boom_agent, persona, user_turn_fn, SimulationConfig(max_turns=5, stop_phrases=("[END]",))
    )
    assert result["ended_reason"] == "user_stop"
    assert result["turn_count"] == 0


def test_agent_stop_phrase_ends_after_recording_that_turn():
    persona = SimulatedPersona(goal="g")

    def user_turn_fn(persona, history):
        return "hi"

    def agent_turn_fn(user_message, history):
        return "goodbye [DONE]"

    result = simulate_conversation(
        agent_turn_fn,
        persona,
        user_turn_fn,
        SimulationConfig(max_turns=5, stop_on_agent_phrases=("[DONE]",)),
    )
    assert result["ended_reason"] == "agent_stop"
    assert result["turn_count"] == 1


def test_opening_message_used_verbatim_for_turn_one():
    persona = SimulatedPersona(goal="g", opening_message="fixed opener")

    def user_turn_fn(persona, history):
        return None  # turn 2+ ends it

    result = simulate_conversation(
        _agent_echo, persona, user_turn_fn, SimulationConfig(max_turns=5)
    )
    assert result["turns"][0]["user"] == "fixed opener"


def test_exceptions_from_callbacks_propagate():
    persona = SimulatedPersona(goal="g")

    def bad_agent(user_message, history):
        raise ValueError("boom")

    def user_turn_fn(persona, history):
        return "hi"

    with pytest.raises(ValueError, match="boom"):
        simulate_conversation(bad_agent, persona, user_turn_fn, SimulationConfig(max_turns=3))


def test_to_conversation_session_matches_manual_add_turn():
    persona = SimulatedPersona(goal="g")
    calls = {"n": 0}

    def user_turn_fn(persona, history):
        calls["n"] += 1
        return f"msg{calls['n']}" if calls["n"] <= 2 else None

    result = simulate_conversation(
        _agent_echo, persona, user_turn_fn, SimulationConfig(max_turns=5)
    )

    session = to_conversation_session(result, "sim-1")
    metrics = session.compute_metrics()

    from agent_evaluator.core.trackers.conversation import ConversationSession

    manual = ConversationSession("sim-1")
    for turn in result["turns"]:
        manual.add_turn(user=turn["user"], agent=turn["agent"])
    manual_metrics = manual.compute_metrics()

    # compare everything except the two independently-stamped timestamps
    d1, d2 = metrics.to_dict(), manual_metrics.to_dict()
    del d1["computed_at"]
    del d2["computed_at"]
    assert d1 == d2


def test_record_simulation_as_candidate_appends_to_queue(tmp_path):
    persona = SimulatedPersona(goal="find refund policy")

    def user_turn_fn(persona, history):
        return None if history else "help"

    def agent_turn_fn(user_message, history):
        return "sure, here is the policy"

    result = simulate_conversation(
        agent_turn_fn, persona, user_turn_fn, SimulationConfig(max_turns=5)
    )

    log_path = str(tmp_path / "candidates.jsonl")
    entry = record_simulation_as_candidate(result, log_path, trigger="sim_test")

    assert entry["question"] == "find refund policy"
    assert entry["response"] == "sure, here is the policy"
    assert entry["trigger"] == "sim_test"
    assert entry["extra"]["turn_count"] == 1

    loaded = load_candidates(log_path)
    assert len(loaded) == 1
    assert loaded[0]["id"] == entry["id"]


def test_record_simulation_as_candidate_handles_zero_turns(tmp_path):
    persona = SimulatedPersona(goal="g")
    result = simulate_conversation(
        _agent_echo, persona, lambda p, h: None, SimulationConfig(max_turns=5)
    )
    log_path = str(tmp_path / "candidates.jsonl")
    entry = record_simulation_as_candidate(result, log_path)
    assert entry["response"] == ""
    with open(log_path) as f:
        assert json.loads(f.readline())["response"] == ""
