"""
tests/test_spec052_trajectory_judging.py
=========================================
SPEC-052 — LLMJudge.judge_trajectory(): Agent-as-a-Judge style step-level
judgment of the agent's tool-call trajectory, in a single LLM call.
"""

from __future__ import annotations

from unittest.mock import patch

from agent_evaluator import PerformanceMonitor
from agent_evaluator.integrations.llm_judge import LLMJudge, _extract_trajectory_step


class TestExtractTrajectoryStep:
    def test_extracts_name_params_result_success(self):
        step = _extract_trajectory_step(
            {"tool_name": "search", "parameters": {"q": "x"}, "result": "y", "success": True},
            0,
        )
        assert step == {
            "step_index": 0,
            "tool_name": "search",
            "params": {"q": "x"},
            "result": "y",
            "success": True,
        }

    def test_key_priority_tool_then_name(self):
        assert _extract_trajectory_step({"tool": "a"}, 1)["tool_name"] == "a"
        assert _extract_trajectory_step({"name": "b"}, 1)["tool_name"] == "b"
        assert _extract_trajectory_step({"tool_name": "c", "name": "d"}, 1)["tool_name"] == "c"

    def test_args_and_output_fallback_keys(self):
        step = _extract_trajectory_step({"name": "t", "args": {"x": 1}, "output": "r"}, 2)
        assert step["params"] == {"x": 1}
        assert step["result"] == "r"

    def test_plain_string_call(self):
        step = _extract_trajectory_step("web_search", 0)
        assert step["tool_name"] == "web_search"
        assert step["success"] is True

    def test_default_success_true_when_absent(self):
        step = _extract_trajectory_step({"name": "t"}, 0)
        assert step["success"] is True


class TestJudgeTrajectorySkipsWithoutToolCalls:
    def test_empty_list_skips(self):
        judge = LLMJudge(model="claude-haiku-4-5-20251001")
        result = judge.judge_trajectory("t1", question="q", tool_calls=[], final_response="r")
        assert result == {"task_id": "t1", "skipped": True, "reason": "no_tool_calls"}

    def test_none_skips(self):
        judge = LLMJudge(model="claude-haiku-4-5-20251001")
        result = judge.judge_trajectory("t1", question="q", tool_calls=None, final_response="r")
        assert result["skipped"] is True
        assert result["reason"] == "no_tool_calls"

    def test_skip_does_not_call_dispatcher(self):
        judge = LLMJudge(model="claude-haiku-4-5-20251001")
        judge._call_judge_trajectory = lambda *a, **kw: (_ for _ in ()).throw(
            AssertionError("should not be called")
        )
        judge.judge_trajectory("t1", question="q", tool_calls=[], final_response="r")


class TestJudgeTrajectoryDispatch:
    def _judge(self, **kw):
        kw.setdefault("sample_rate", 1.0)
        return LLMJudge(model="claude-haiku-4-5-20251001", **kw)

    def test_successful_call_returns_scores_and_flags(self):
        judge = self._judge()
        judge._call_judge_trajectory = lambda *a, **kw: {
            "task_id": "t1",
            "skipped": False,
            "scores": {"trajectory_quality": 3.5},
            "flagged_steps": [{"step_index": 1, "reasoning": "redundant"}],
            "reasoning": "overall ok",
            "model": "claude-haiku-4-5-20251001",
            "cost_usd": 0.001,
        }
        result = judge.judge_trajectory(
            "t1",
            question="q",
            tool_calls=[{"name": "search", "success": True}, {"name": "search", "success": True}],
            final_response="r",
        )
        assert result["scores"]["trajectory_quality"] == 3.5
        assert result["flagged_steps"] == [{"step_index": 1, "reasoning": "redundant"}]
        assert judge.trajectory_results[-1]["task_id"] == "t1"
        assert judge.trajectory_results[-1]["tool_calls"][0]["name"] == "search"

    def test_sample_rate_zero_always_skips(self):
        judge = self._judge(sample_rate=0.0)
        judge._call_judge_trajectory = lambda *a, **kw: (_ for _ in ()).throw(
            AssertionError("should not be called")
        )
        result = judge.judge_trajectory(
            "t1",
            question="q",
            tool_calls=[{"name": "x"}],
            final_response="r",
        )
        assert result["skipped"] is True

    def test_force_bypasses_sample_rate(self):
        judge = self._judge(sample_rate=0.0)
        judge._call_judge_trajectory = lambda *a, **kw: {
            "task_id": "t1",
            "skipped": False,
            "scores": {"trajectory_quality": 4.0},
            "flagged_steps": [],
            "reasoning": "ok",
            "model": "m",
            "cost_usd": 0.0,
        }
        result = judge.judge_trajectory(
            "t1",
            question="q",
            tool_calls=[{"name": "x"}],
            final_response="r",
            force=True,
        )
        assert result["skipped"] is False

    def test_error_increments_consecutive_errors_and_auto_disables(self):
        judge = self._judge()
        judge._call_judge_trajectory = lambda *a, **kw: {
            "task_id": "t1",
            "skipped": False,
            "error": "boom",
            "scores": None,
            "model": "m",
            "cost_usd": 0.0,
        }
        for _ in range(3):
            judge.judge_trajectory(
                "t1", question="q", tool_calls=[{"name": "x"}], final_response="r"
            )
        assert judge._disabled_reason is not None
        result = judge.judge_trajectory(
            "t1",
            question="q",
            tool_calls=[{"name": "x"}],
            final_response="r",
        )
        assert result["skipped"] is True
        assert result["reason"] == judge._disabled_reason

    def test_success_resets_consecutive_errors(self):
        judge = self._judge()
        judge._call_judge_trajectory = lambda *a, **kw: {
            "task_id": "t1",
            "skipped": False,
            "error": "boom",
            "scores": None,
            "model": "m",
            "cost_usd": 0.0,
        }
        judge.judge_trajectory("t1", question="q", tool_calls=[{"name": "x"}], final_response="r")
        assert judge._consecutive_errors == 1

        judge._call_judge_trajectory = lambda *a, **kw: {
            "task_id": "t1",
            "skipped": False,
            "scores": {"trajectory_quality": 5.0},
            "flagged_steps": [],
            "reasoning": "ok",
            "model": "m",
            "cost_usd": 0.0,
        }
        judge.judge_trajectory("t1", question="q", tool_calls=[{"name": "x"}], final_response="r")
        assert judge._consecutive_errors == 0

    def test_budget_exhausted_skips(self):
        judge = self._judge(budget_per_day=0.0001)
        with patch.object(judge, "_check_budget", return_value=False):
            result = judge.judge_trajectory(
                "t1",
                question="q",
                tool_calls=[{"name": "x"}],
                final_response="r",
            )
        assert result["skipped"] is True
        assert result["reason"] == "budget_exceeded"

    def test_does_not_pollute_absolute_judge_results(self):
        judge = self._judge()
        judge._call_judge_trajectory = lambda *a, **kw: {
            "task_id": "t1",
            "skipped": False,
            "scores": {"trajectory_quality": 4.0},
            "flagged_steps": [],
            "reasoning": "ok",
            "model": "m",
            "cost_usd": 0.0,
        }
        judge.judge_trajectory("t1", question="q", tool_calls=[{"name": "x"}], final_response="r")
        assert judge.results == []
        assert judge.pairwise_results == []


class TestCallDispatchNoApiKey:
    def test_claude_no_api_key_returns_error(self):
        judge = LLMJudge(model="claude-haiku-4-5-20251001")
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": ""}, clear=False):
            result = judge._call_claude_trajectory("t1", "q", [{"name": "x"}], "r", None)
        assert result["scores"] is None
        assert "ANTHROPIC_API_KEY" in (result.get("error") or "")

    def test_openai_no_api_key_returns_error(self):
        judge = LLMJudge(model="gpt-4o-mini")
        with patch.dict("os.environ", {"OPENAI_API_KEY": ""}, clear=False):
            result = judge._call_openai_trajectory("t1", "q", [{"name": "x"}], "r", None)
        assert result["scores"] is None
        assert "OPENAI_API_KEY" in (result.get("error") or "")


class TestParseTrajectoryResponse:
    def test_parses_valid_json(self):
        judge = LLMJudge(model="claude-haiku-4-5-20251001")
        raw = (
            '{"trajectory_quality": 4.2, '
            '"flagged_steps": [{"step_index": 0, "reasoning": "bad"}], '
            '"reasoning": "summary"}'
        )
        result = judge._parse_trajectory_response("t1", raw, 0.001)
        assert result["scores"]["trajectory_quality"] == 4.2
        assert result["flagged_steps"] == [{"step_index": 0, "reasoning": "bad"}]

    def test_clamps_quality_to_0_5(self):
        judge = LLMJudge(model="claude-haiku-4-5-20251001")
        raw = '{"trajectory_quality": 99, "flagged_steps": [], "reasoning": "x"}'
        result = judge._parse_trajectory_response("t1", raw, 0.0)
        assert result["scores"]["trajectory_quality"] == 5.0

    def test_strips_markdown_fences(self):
        judge = LLMJudge(model="claude-haiku-4-5-20251001")
        raw = '```json\n{"trajectory_quality": 3.0, "flagged_steps": [], "reasoning": "x"}\n```'
        result = judge._parse_trajectory_response("t1", raw, 0.0)
        assert result["scores"]["trajectory_quality"] == 3.0

    def test_malformed_json_returns_error(self):
        judge = LLMJudge(model="claude-haiku-4-5-20251001")
        result = judge._parse_trajectory_response("t1", "not json", 0.0)
        assert result["scores"] is None
        assert "parse_error" in result["error"]

    def test_non_dict_flagged_step_items_are_skipped(self):
        judge = LLMJudge(model="claude-haiku-4-5-20251001")
        raw = '{"trajectory_quality": 2.0, "flagged_steps": ["bad", 1, null], "reasoning": "x"}'
        result = judge._parse_trajectory_response("t1", raw, 0.0)
        assert result["flagged_steps"] == []

    def test_missing_step_index_is_skipped(self):
        judge = LLMJudge(model="claude-haiku-4-5-20251001")
        raw = '{"trajectory_quality": 2.0, "flagged_steps": [{"reasoning": "x"}], "reasoning": "y"}'
        result = judge._parse_trajectory_response("t1", raw, 0.0)
        assert result["flagged_steps"] == []


class TestMonitorWiring:
    def test_trajectory_results_surfaced_in_extra_metrics(self, tmp_path):
        mon = PerformanceMonitor(output_dir=str(tmp_path))
        judge = LLMJudge(model="claude-haiku-4-5-20251001", sample_rate=1.0)
        judge._call_judge_trajectory = lambda *a, **kw: {
            "task_id": "t1",
            "skipped": False,
            "scores": {"trajectory_quality": 4.0},
            "flagged_steps": [],
            "reasoning": "ok",
            "model": "m",
            "cost_usd": 0.001,
        }
        judge.judge_trajectory("t1", question="q", tool_calls=[{"name": "x"}], final_response="r")
        mon.llm_judge = judge

        from agent_evaluator import create_taskresult

        mon.record_task(
            create_taskresult(task_id="t1", question="q", response="r", execution_time=0.1)
        )

        import json

        path = mon.save_to_file("run")
        data = json.loads(open(path).read())
        traj = data["extra_metrics"].get("llm_judge_trajectory")
        assert isinstance(traj, list) and traj[0]["task_id"] == "t1"

    def test_skipped_runs_are_excluded_from_extra_metrics(self, tmp_path):
        mon = PerformanceMonitor(output_dir=str(tmp_path))
        judge = LLMJudge(model="claude-haiku-4-5-20251001", sample_rate=0.0)
        judge.judge_trajectory("t1", question="q", tool_calls=[{"name": "x"}], final_response="r")
        mon.llm_judge = judge

        from agent_evaluator import create_taskresult

        mon.record_task(
            create_taskresult(task_id="t1", question="q", response="r", execution_time=0.1)
        )

        import json

        path = mon.save_to_file("run")
        data = json.loads(open(path).read())
        assert "llm_judge_trajectory" not in data["extra_metrics"]

    def test_no_judge_trajectory_calls_is_unchanged(self, tmp_path):
        mon = PerformanceMonitor(output_dir=str(tmp_path))

        from agent_evaluator import create_taskresult

        mon.record_task(
            create_taskresult(task_id="t1", question="q", response="r", execution_time=0.1)
        )

        import json

        path = mon.save_to_file("run")
        data = json.loads(open(path).read())
        assert "llm_judge_trajectory" not in data["extra_metrics"]

    def test_gate_scores_unaffected_by_trajectory_judging(self, tmp_path):
        def _run(out_dir, with_trajectory: bool):
            mon = PerformanceMonitor(output_dir=str(out_dir))
            if with_trajectory:
                judge = LLMJudge(model="claude-haiku-4-5-20251001", sample_rate=1.0)
                judge._call_judge_trajectory = lambda *a, **kw: {
                    "task_id": "t1",
                    "skipped": False,
                    "scores": {"trajectory_quality": 1.0},
                    "flagged_steps": [{"step_index": 0, "reasoning": "bad"}],
                    "reasoning": "x",
                    "model": "m",
                    "cost_usd": 0.0,
                }
                judge.judge_trajectory(
                    "t1",
                    question="q",
                    tool_calls=[{"name": "x"}],
                    final_response="same answer",
                )
                mon.llm_judge = judge

            from agent_evaluator import create_taskresult

            mon.record_task(
                create_taskresult(
                    task_id="t1",
                    question="q",
                    response="same answer",
                    ground_truth="same answer",
                    execution_time=0.1,
                )
            )
            import json

            path = mon.save_to_file("run")
            return json.loads(open(path).read())

        d1 = _run(tmp_path / "a", with_trajectory=False)
        d2 = _run(tmp_path / "b", with_trajectory=True)
        assert (
            d1["extra_metrics"]["harness_groups"]["A"]["score"]
            == d2["extra_metrics"]["harness_groups"]["A"]["score"]
        )


class TestReportRender:
    """Report-quality audit (2026-12-22): `insights.trajectory_judgment` had a
    section in insights.py but no corresponding render — the CLAUDE.md
    "adding an insight section" checklist step 4 was missed when SPEC-052
    shipped. Covers the fix: `_build_trajectory_judgment` wired into the
    evgrp-stats evidence group."""

    def _mon_with_trajectory(self, tmp_path, *, flagged=False):
        from agent_evaluator import PerformanceMonitor, create_taskresult

        mon = PerformanceMonitor(output_dir=str(tmp_path))
        judge = LLMJudge(model="claude-haiku-4-5-20251001", sample_rate=1.0)
        flagged_steps = (
            [{"step_index": 1, "reasoning": "redundant retry of the same search"}]
            if flagged else []
        )
        judge._call_judge_trajectory = lambda *a, **kw: {
            "task_id": "t1",
            "skipped": False,
            "scores": {"trajectory_quality": 1.5 if flagged else 4.5},
            "flagged_steps": flagged_steps,
            "reasoning": "took a roundabout path" if flagged else "direct and efficient",
            "model": "m",
            "cost_usd": 0.001,
        }
        judge.judge_trajectory("t1", question="q", tool_calls=[{"name": "x"}], final_response="r")
        mon.llm_judge = judge
        mon.record_task(
            create_taskresult(task_id="t1", question="q", response="r",
                               ground_truth="r", execution_time=0.1)
        )
        return mon

    def test_section_renders_with_trajectory_data(self, tmp_path):
        from agent_evaluator.reporting.comprehensive_report import (
            generate_comprehensive_html_report,
        )

        html = generate_comprehensive_html_report(self._mon_with_trajectory(tmp_path))
        assert 'id="trajectory-judgment"' in html
        assert "Trajectory Judgment" in html
        assert "4.50 / 5" in html

    def test_flagged_steps_shown(self, tmp_path):
        from agent_evaluator.reporting.comprehensive_report import (
            generate_comprehensive_html_report,
        )

        html = generate_comprehensive_html_report(
            self._mon_with_trajectory(tmp_path, flagged=True)
        )
        assert "redundant retry of the same search" in html

    def test_absent_without_trajectory_data(self, tmp_path):
        from agent_evaluator import PerformanceMonitor, create_taskresult
        from agent_evaluator.reporting.comprehensive_report import (
            generate_comprehensive_html_report,
        )

        mon = PerformanceMonitor(output_dir=str(tmp_path))
        mon.record_task(
            create_taskresult(task_id="t1", question="q", response="r",
                               ground_truth="r", execution_time=0.1)
        )
        html = generate_comprehensive_html_report(mon)
        assert 'id="trajectory-judgment"' not in html

    def test_toc_label_present(self, tmp_path):
        from agent_evaluator.reporting.comprehensive_report import (
            generate_comprehensive_html_report,
        )

        html = generate_comprehensive_html_report(self._mon_with_trajectory(tmp_path))
        assert '<a href="#trajectory-judgment">Trajectory</a>' in html
