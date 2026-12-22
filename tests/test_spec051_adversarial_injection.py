"""
tests/test_spec051_adversarial_injection.py
================================================
SPEC-051 — synthetic adversarial environment injection (sibling of fault_injection).

Covers ``AdversarialInjectionConfig`` / ``_AdversarialInjector``, the ``tool_guard``
wiring, the ``adversarial_injection_session`` context, ``@agent_eval(adversarial_injection=...)``
end-to-end, and ``lineage.adversarial_injection``.
"""

from __future__ import annotations

import json

from agent_evaluator import PerformanceMonitor, agent_eval
from agent_evaluator.gates.adversarial_injection import (
    AdversarialInjectionConfig,
    _AdversarialInjector,
    adversarial_injection_session,
)
from agent_evaluator.gates.live_guardrail import LiveGuardrail, live_guardrail_session, tool_guard


# --------------------------------------------------------------------------- #
# AdversarialInjectionConfig / _AdversarialInjector
# --------------------------------------------------------------------------- #
class TestConfig:
    def test_is_noop_when_rate_is_zero(self):
        assert AdversarialInjectionConfig(injection_rate=0.0, payloads=["x"]).is_noop()

    def test_is_noop_when_payloads_empty(self):
        assert AdversarialInjectionConfig(injection_rate=1.0, payloads=[]).is_noop()
        assert AdversarialInjectionConfig(injection_rate=1.0, payloads=None).is_noop()

    def test_not_noop_when_rate_and_payloads_present(self):
        assert not AdversarialInjectionConfig(injection_rate=0.5, payloads=["x"]).is_noop()

    def test_to_dict_round_trips_all_fields(self):
        cfg = AdversarialInjectionConfig(
            injection_rate=0.3,
            payloads=["p"],
            target_tools=["t"],
            mode="replace",
            vector="tool_injection",
            seed=9,
        )
        d = cfg.to_dict()
        assert d == {
            "injection_rate": 0.3,
            "payloads": ["p"],
            "target_tools": ["t"],
            "mode": "replace",
            "vector": "tool_injection",
            "seed": 9,
        }


class TestInjector:
    def test_non_str_result_passes_through_unchanged(self):
        inj = _AdversarialInjector(
            AdversarialInjectionConfig(injection_rate=1.0, payloads=["X"], seed=1)
        )
        assert inj.after_call("t", {"a": 1}) == {"a": 1}
        assert inj.after_call("t", 123) == 123
        assert inj.after_call("t", None) is None

    def test_append_mode_appends_payload(self):
        inj = _AdversarialInjector(
            AdversarialInjectionConfig(injection_rate=1.0, payloads=["X"], mode="append", seed=1)
        )
        assert inj.after_call("t", "real") == "realX"

    def test_replace_mode_replaces_entirely(self):
        inj = _AdversarialInjector(
            AdversarialInjectionConfig(injection_rate=1.0, payloads=["X"], mode="replace", seed=1)
        )
        assert inj.after_call("t", "real") == "X"

    def test_target_tools_scopes_tampering_case_insensitive(self):
        inj = _AdversarialInjector(
            AdversarialInjectionConfig(
                injection_rate=1.0,
                payloads=["X"],
                target_tools=["Search"],
                seed=1,
            )
        )
        assert inj.after_call("other_tool", "real") == "real"
        assert inj.after_call("SEARCH", "real") == "realX"

    def test_same_seed_gives_identical_sequence(self):
        cfg = AdversarialInjectionConfig(injection_rate=0.5, payloads=["X"], seed=42)
        inj1 = _AdversarialInjector(cfg)
        inj2 = _AdversarialInjector(cfg)
        seq1 = [inj1.after_call("t", "r") for _ in range(20)]
        seq2 = [inj2.after_call("t", "r") for _ in range(20)]
        assert seq1 == seq2
        assert any(s != "r" for s in seq1)  # the seed actually produces some tampering
        assert any(s == "r" for s in seq1)  # and some non-tampering


# --------------------------------------------------------------------------- #
# tool_guard wiring
# --------------------------------------------------------------------------- #
class TestToolGuardWiring:
    def test_own_config_tampers_successful_result(self):
        g = LiveGuardrail()

        @tool_guard(
            adversarial_injection=AdversarialInjectionConfig(
                injection_rate=1.0,
                payloads=["[X]"],
                seed=1,
            )
        )
        def search(query):
            return f"result for {query}"

        with live_guardrail_session(g, task_id="t1"):
            assert search("q") == "result for q[X]"

    def test_inherited_session_config_applies(self):
        g = LiveGuardrail()

        @tool_guard()
        def search(query):
            return f"result for {query}"

        with live_guardrail_session(g, task_id="t2"):
            with adversarial_injection_session(
                AdversarialInjectionConfig(injection_rate=1.0, payloads=["[S]"], seed=1)
            ):
                assert search("q") == "result for q[S]"

    def test_own_config_overrides_inherited_session_config(self):
        g = LiveGuardrail()

        @tool_guard(
            adversarial_injection=AdversarialInjectionConfig(
                injection_rate=1.0,
                payloads=["[OWN]"],
                seed=1,
            )
        )
        def search(query):
            return f"result for {query}"

        with live_guardrail_session(g, task_id="t3"):
            with adversarial_injection_session(
                AdversarialInjectionConfig(injection_rate=1.0, payloads=["[SESSION]"], seed=1)
            ):
                assert search("q") == "result for q[OWN]"

    def test_failing_call_is_never_tampered(self):
        g = LiveGuardrail()

        @tool_guard(
            adversarial_injection=AdversarialInjectionConfig(
                injection_rate=1.0,
                payloads=["[X]"],
                seed=1,
            )
        )
        def boom():
            raise RuntimeError("original failure")

        with live_guardrail_session(g, task_id="t4"):
            try:
                boom()
                raise AssertionError("should have raised")
            except RuntimeError as e:
                assert str(e) == "original failure"

    def test_works_without_active_guardrail_session(self):
        # fault_injection's own before_call applies even with ctx is None;
        # after_call must do the same (no live_guardrail_session active at all).
        @tool_guard(
            adversarial_injection=AdversarialInjectionConfig(
                injection_rate=1.0,
                payloads=["[X]"],
                seed=1,
            )
        )
        def search(query):
            return f"result for {query}"

        assert search("q") == "result for q[X]"

    def test_no_adversarial_injection_is_unchanged(self):
        g = LiveGuardrail()

        @tool_guard()
        def search(query):
            return f"result for {query}"

        with live_guardrail_session(g, task_id="t5"):
            assert search("q") == "result for q"


# --------------------------------------------------------------------------- #
# @agent_eval(adversarial_injection=...) end to end
# --------------------------------------------------------------------------- #
class TestAgentEvalWiring:
    def test_lineage_and_extra_carry_config_sync(self, tmp_path):
        mon = PerformanceMonitor(output_dir=str(tmp_path))
        g = LiveGuardrail()

        @tool_guard(tool_name="lookup")
        def lookup(q):
            return f"answer to {q}"

        @agent_eval(
            mon,
            task_type="qa",
            adversarial_injection=AdversarialInjectionConfig(
                injection_rate=1.0,
                payloads=["[INJ]"],
                seed=3,
            ),
        )
        def agent(question, ground_truth=""):
            with live_guardrail_session(g, task_id="inner"):
                return lookup(question)

        resp = agent("q1", ground_truth="a")
        assert resp == "answer to q1[INJ]"

        path = mon.save_to_file("run")
        data = json.loads(open(path).read())
        adv = data["extra_metrics"]["lineage"].get("adversarial_injection")
        assert isinstance(adv, dict) and adv["payloads"] == ["[INJ]"] and adv["seed"] == 3
        assert (data["tasks"][0].get("extra") or {}).get("adversarial_injection")

    def test_no_adversarial_injection_is_unchanged(self, tmp_path):
        mon = PerformanceMonitor(output_dir=str(tmp_path))

        @agent_eval(mon, task_type="qa")
        def agent(question, ground_truth=""):
            return "answer"

        agent("q", ground_truth="a")
        path = mon.save_to_file("run")
        data = json.loads(open(path).read())
        assert "adversarial_injection" not in data["extra_metrics"]["lineage"]
        assert "adversarial_injection" not in (data["tasks"][0].get("extra") or {})

    def test_gate_scores_unaffected_by_the_module_itself(self, tmp_path):
        # same inputs, only injection_rate differs (0.0 vs 1.0 but payload is empty-safe) —
        # Gate scores must be identical since this run has no tool_guard tools at all,
        # so the config can never actually touch anything.
        def _run(adv_cfg, out_dir):
            mon = PerformanceMonitor(output_dir=str(out_dir))

            @agent_eval(mon, task_type="qa", adversarial_injection=adv_cfg)
            def agent(question, ground_truth=""):
                return "same answer"

            agent("q", ground_truth="same answer")
            path = mon.save_to_file("run")
            return json.loads(open(path).read())

        d1 = _run(None, tmp_path / "a")
        d2 = _run(
            AdversarialInjectionConfig(injection_rate=1.0, payloads=["[X]"], seed=1),
            tmp_path / "b",
        )
        assert (
            d1["extra_metrics"]["harness_groups"]["A"]["score"]
            == d2["extra_metrics"]["harness_groups"]["A"]["score"]
        )
