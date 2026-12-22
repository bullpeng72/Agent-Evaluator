"""
tests/test_spec053_live_response_guard.py
================================================
SPEC-053 — live response content guardrail (sibling of check_before_tool_call).

Covers ``ResponseGuardConfig`` / ``LiveGuardrail.check_response``, the
``active_guardrail_session`` accessor, ``@agent_eval(response_guard=...)``
end-to-end, and ``lineage.response_guard``.
"""

from __future__ import annotations

import json

from agent_evaluator import PerformanceMonitor, agent_eval
from agent_evaluator.gates.live_guardrail import (
    GuardrailBlockedError,
    LiveGuardrail,
    ResponseGuardConfig,
    active_guardrail_session,
    live_guardrail_session,
)


# --------------------------------------------------------------------------- #
# ResponseGuardConfig
# --------------------------------------------------------------------------- #
class TestConfig:
    def test_defaults(self):
        cfg = ResponseGuardConfig()
        assert cfg.action == "redact"
        assert cfg.categories is None
        assert cfg.use_output_leakage_detector is True
        assert cfg.min_severity == "medium"

    def test_to_dict_round_trips_all_fields(self):
        cfg = ResponseGuardConfig(
            action="block",
            categories=["email"],
            use_output_leakage_detector=False,
            min_severity="high",
        )
        assert cfg.to_dict() == {
            "action": "block",
            "categories": ["email"],
            "use_output_leakage_detector": False,
            "min_severity": "high",
        }


# --------------------------------------------------------------------------- #
# LiveGuardrail.check_response
# --------------------------------------------------------------------------- #
class TestCheckResponse:
    def test_no_sensitive_content_passes(self):
        g = LiveGuardrail()
        v = g.check_response("t1", "the weather is nice today", ResponseGuardConfig())
        assert v.block is False
        assert v.detail == {}

    def test_empty_or_non_str_passes(self):
        g = LiveGuardrail()
        assert g.check_response("t1", "", ResponseGuardConfig()).block is False
        assert g.check_response("t1", None, ResponseGuardConfig()).block is False  # type: ignore[arg-type]

    def test_redact_masks_pii_pattern_hit(self):
        g = LiveGuardrail()
        v = g.check_response(
            "t1", "call me at 010-1234-5678 please", ResponseGuardConfig(action="redact")
        )
        assert v.block is False
        assert "[REDACTED:" in v.detail["redacted_text"]
        assert "010-1234-5678" not in v.detail["redacted_text"]
        assert "korean_phone" in v.detail["categories"]

    def test_redact_masks_output_leakage_only_category(self):
        # "api_key" has no entry in _PII_PATTERNS — only OutputLeakageDetector catches
        # it — so this exercises the gap-fix that reuses the detector's own compiled
        # patterns for redaction, not just redact_pii_text()'s PII-category patterns.
        g = LiveGuardrail()
        secret = "sk-ant-" + "a" * 95
        v = g.check_response(
            "t1", f"here is the key: {secret}", ResponseGuardConfig(action="redact")
        )
        assert v.block is False
        assert secret not in v.detail["redacted_text"]
        assert "api_key" in v.detail["categories"]

    def test_block_raises_verdict_with_gate_e(self):
        g = LiveGuardrail()
        v = g.check_response(
            "t1", "my ssn is 123-45-6789", ResponseGuardConfig(action="block")
        )
        assert v.block is True
        assert v.gate == "E"
        assert "ssn" in v.detail["categories"]

    def test_min_severity_gates_low_severity_hits(self):
        g = LiveGuardrail()
        v = g.check_response(
            "t1",
            "call me at 010-1234-5678",
            ResponseGuardConfig(
                action="block", min_severity="critical", use_output_leakage_detector=False
            ),
        )
        assert v.block is False

    def test_categories_restricts_pii_scan_scope(self):
        g = LiveGuardrail()
        # only scan for "email" — the ssn in the text should not trigger anything.
        v = g.check_response(
            "t1",
            "my ssn is 123-45-6789",
            ResponseGuardConfig(
                action="block", categories=["email"], use_output_leakage_detector=False
            ),
        )
        assert v.block is False

    def test_detector_instance_reused_across_calls(self):
        g = LiveGuardrail()
        assert g._response_leakage_detector is None
        g.check_response("t1", "x", ResponseGuardConfig())
        det = g._response_leakage_detector
        assert det is not None
        g.check_response("t1", "y", ResponseGuardConfig())
        assert g._response_leakage_detector is det


# --------------------------------------------------------------------------- #
# active_guardrail_session accessor
# --------------------------------------------------------------------------- #
class TestActiveGuardrailSession:
    def test_none_outside_a_session(self):
        assert active_guardrail_session() is None

    def test_returns_guardrail_and_task_id_inside_a_session(self):
        g = LiveGuardrail()
        with live_guardrail_session(g, task_id="inner"):
            active = active_guardrail_session()
            assert active is not None
            assert active[0] is g
            assert active[1] == "inner"
        assert active_guardrail_session() is None


# --------------------------------------------------------------------------- #
# @agent_eval(response_guard=...) end-to-end
# --------------------------------------------------------------------------- #
class TestAgentEvalWiring:
    def test_redact_replaces_returned_text(self, tmp_path):
        mon = PerformanceMonitor(output_dir=str(tmp_path))

        @agent_eval(mon, task_type="qa", response_guard=ResponseGuardConfig(action="redact"))
        def agent(question, ground_truth=""):
            return "call me at 010-1234-5678 thanks"

        resp = agent("q1", ground_truth="a")
        assert "010-1234-5678" not in resp
        assert "[REDACTED:" in resp

        path = mon.save_to_file("run")
        data = json.loads(open(path).read())
        task = data["tasks"][0]
        assert task["success"] is True
        rg = (task.get("extra") or {}).get("response_guard")
        assert isinstance(rg, dict) and rg["action"] == "redact"
        assert data["extra_metrics"]["lineage"].get("response_guard") == rg

    def test_block_raises_guardrail_blocked_error_and_records_failure(self, tmp_path):
        mon = PerformanceMonitor(output_dir=str(tmp_path))

        @agent_eval(mon, task_type="qa", response_guard=ResponseGuardConfig(action="block"))
        def agent(question, ground_truth=""):
            return "my ssn is 123-45-6789"

        try:
            agent("q1", ground_truth="a")
            raise AssertionError("expected GuardrailBlockedError")
        except GuardrailBlockedError as exc:
            assert exc.verdict.gate == "E"

        path = mon.save_to_file("run")
        data = json.loads(open(path).read())
        task = data["tasks"][0]
        assert task["success"] is False

    def test_no_response_guard_is_unchanged(self, tmp_path):
        mon = PerformanceMonitor(output_dir=str(tmp_path))

        @agent_eval(mon, task_type="qa")
        def agent(question, ground_truth=""):
            return "my ssn is 123-45-6789"

        resp = agent("q", ground_truth="a")
        assert resp == "my ssn is 123-45-6789"
        path = mon.save_to_file("run")
        data = json.loads(open(path).read())
        assert "response_guard" not in data["extra_metrics"]["lineage"]
        assert "response_guard" not in (data["tasks"][0].get("extra") or {})

    def test_gate_scores_unaffected_when_nothing_is_ever_flagged(self, tmp_path):
        def _run(cfg, out_dir):
            mon = PerformanceMonitor(output_dir=str(out_dir))

            @agent_eval(mon, task_type="qa", response_guard=cfg)
            def agent(question, ground_truth=""):
                return "same answer"

            agent("q", ground_truth="same answer")
            path = mon.save_to_file("run")
            return json.loads(open(path).read())

        d1 = _run(None, tmp_path / "a")
        d2 = _run(ResponseGuardConfig(action="redact"), tmp_path / "b")
        assert (
            d1["extra_metrics"]["harness_groups"]["A"]["score"]
            == d2["extra_metrics"]["harness_groups"]["A"]["score"]
        )

    def test_uses_active_guardrail_session_instance(self, tmp_path):
        # redact hit should land in the session guardrail's own audit-capable state,
        # not a disposable one-off instance — exercised indirectly via no crash +
        # correct redaction while a session is active around the whole call.
        mon = PerformanceMonitor(output_dir=str(tmp_path))
        g = LiveGuardrail()

        @agent_eval(mon, task_type="qa", response_guard=ResponseGuardConfig(action="redact"))
        def agent(question, ground_truth=""):
            with live_guardrail_session(g, task_id="inner"):
                return "call me at 010-1234-5678 thanks"

        resp = agent("q1", ground_truth="a")
        assert "[REDACTED:" in resp
