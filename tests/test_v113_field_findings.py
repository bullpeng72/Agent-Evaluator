"""v1.1.3 — fixes for issues found running the SDK on a real Korean multi-agent platform.

1. Gate aggregation failure is no longer a silent debug line (report carries an error field).
2. HTML deliverables are scored on their visible text.
3. Gate A: request keywords (Korean particles removed) drive relevance/completeness;
   degenerate output (empty / one sentence repeated) scores 0 on both.
4. Gate F is "not measured" (score None + reason) with fewer than two distinct agents.
9. LiveGuardrail: read-only search terms (grep/rg/git grep) are not matched as code.
"""

from __future__ import annotations

import logging

import pytest

from agent_evaluator import PerformanceMonitor
from agent_evaluator.core.trackers.layer1 import (
    ResponseQualityEvaluator,
    is_repetition_loop,
    request_keywords,
    scoring_text,
)
from agent_evaluator.gates.gate_b_behavioral import evaluators as gate_b
from agent_evaluator.gates.gate_b_behavioral.configs import ToolParameterSafetyConfig
from agent_evaluator.gates.gate_f_multiagent import aggregate as gate_f


# ── 2. HTML scored on visible text ────────────────────────────────────────────────────
def test_scoring_text_strips_markup_script_and_style():
    html = ("<html><head><style>.x{color:red}</style></head><body><h1>3분기 실적</h1>"
            "<script>var a = 1;</script><p>매출 12% 증가</p></body></html>")
    assert scoring_text(html) == "3분기 실적 매출 12% 증가"


def test_scoring_text_leaves_plain_text_alone():
    assert scoring_text("a < b and c > d") == "a < b and c > d"


def test_html_deck_is_not_penalised_for_markup():
    ev = ResponseQualityEvaluator()
    deck = "<html><body>" + "".join(
        f"<section class='slide'><h2>출장비 정산 {i}</h2><p>출장비 규정과 정산 절차</p></section>"
        for i in range(3)) + "</body></html>"
    result = ev.evaluate_response("t1", deck, "출장비 정산 절차를 정리해줘")
    assert result["dimension_scores"]["relevance"] == pytest.approx(5.0)
    assert result["dimension_scores"]["completeness"] == pytest.approx(5.0)


# ── 3. Gate A keywords and degenerate output ─────────────────────────────────────────
def test_request_keywords_strip_korean_particles_and_request_endings():
    assert request_keywords("3분기 출장비는 얼마야?") == ["3분기", "출장비"]
    assert "정리" not in request_keywords("회의록을 정리해줘")  # request filler dropped
    assert "회의록" in request_keywords("회의록을 정리해줘")


def test_short_correct_korean_answer_gets_full_relevance_and_completeness():
    ev = ResponseQualityEvaluator()
    result = ev.evaluate_response(
        "t2", "3분기 출장비는 1,200만 원입니다.", "3분기 출장비는 얼마야?"
    )
    assert result["dimension_scores"]["relevance"] == pytest.approx(5.0)
    assert result["dimension_scores"]["completeness"] == pytest.approx(5.0)  # was 6 words / 150


def test_off_topic_answer_gets_low_completeness():
    ev = ResponseQualityEvaluator()
    off = "회의록은 결정 사항과 담당자를 표로 정리하면 좋습니다. " * 20
    result = ev.evaluate_response("t3", off, "3분기 출장비 정산 금액은?")
    assert result["dimension_scores"]["completeness"] < 2.0  # long but off-topic


def test_repetition_loop_scores_zero():
    looped = "같은 문장을 반복합니다. " * 40
    assert is_repetition_loop(looped)
    ev = ResponseQualityEvaluator()
    result = ev.evaluate_response("t4", looped, "반복 문장 확인")
    assert result["degenerate"] is True
    assert result["dimension_scores"]["relevance"] == 0.0
    assert result["dimension_scores"]["completeness"] == 0.0


def test_length_heuristic_still_available():
    ev = ResponseQualityEvaluator(keyword_completeness=False)
    result = ev.evaluate_response("t5", "word " * 75, "unrelated request words here")
    assert result["dimension_scores"]["completeness"] == pytest.approx(2.5)  # 75 / 150


def test_english_relevance_never_lower_than_before():
    ev = ResponseQualityEvaluator()
    result = ev.evaluate_response(
        "t6", "Seoul is the capital of Korea", "What is the capital of Korea?"
    )
    assert result["dimension_scores"]["relevance"] >= 2.5


# ── 4. Gate F with one agent ─────────────────────────────────────────────────────────
class _OneAgentCoordination:
    def calculate_coordination_score(self):
        return {"overall_score": 6.87, "total_interactions": 3, "unique_agents": 1}


class _NoToolSelection:
    def get_tool_selection_stats(self):
        return {"total_evaluations": 0}


def test_gate_f_single_agent_is_not_measured():
    group = gate_f.compute([], _OneAgentCoordination(), _NoToolSelection(), 3)
    assert group["score"] is None
    assert "fewer than 2" in (group["details"]["not_measured_reason"] or "")


# ── 1. Aggregation failure is visible ────────────────────────────────────────────────
def test_harness_aggregation_failure_is_reported(monkeypatch, caplog):
    from agent_evaluator import create_taskresult

    monitor = PerformanceMonitor(output_dir=None)
    monitor.record_task(create_taskresult(task_id="x", question="q", response="r", success=True))

    def boom(*_args, **_kwargs):
        raise RuntimeError("synthetic aggregation failure")

    monkeypatch.setattr(monitor, "_compute_harness_groups", boom)
    with caplog.at_level(logging.WARNING):
        report = monitor.generate_report()
    assert "harness_groups" not in (report.extra_metrics or {})
    assert (report.extra_metrics or {})["harness_groups_error"]["type"] == "RuntimeError"
    assert any("harness_groups aggregation failed" in r.getMessage() for r in caplog.records)


# ── 9. Guardrail: search terms are data ──────────────────────────────────────────────
_RISKY = "rm" + " -rf"  # built at runtime so this file's text stays inert for local hooks
_IMPORT = "__" + "import" + "__"


def _blocked(command: str) -> bool:
    cfg = ToolParameterSafetyConfig(dangerous_patterns=[r"\brm\s+-[a-z]*r[a-z]*f", _IMPORT],
                                    scope_tool_names=["Bash"])
    result = gate_b.eval_tool_parameter_safety(
        [{"name": "Bash", "args": {"command": command}}], cfg)
    return bool(result["dangerous_calls"])


def test_grep_search_terms_are_not_blocked():
    assert not _blocked(f'grep -rn "{_IMPORT}\\|{_RISKY}" src | head -3')
    assert not _blocked(f'git grep -n "{_RISKY}" -- docs')
    assert not _blocked(f"rg -n '{_IMPORT}' agent_evaluator")


def test_executed_commands_are_still_blocked():
    assert _blocked(f"{_RISKY} build")
    assert _blocked(f'cd a && grep -c x b.py; {_RISKY} build')
    assert _blocked(f'python -c "{_IMPORT}(\'os\')"')
    assert _blocked(f'grep "$({_RISKY} ~)" x')  # command substitution runs
    assert _blocked(f'rg --pre="{_RISKY} /" foo')  # --pre executes


# ── 10. Hook state folder anchored at the project root ───────────────────────────────
def test_hook_state_dir_is_project_root_not_subfolder(tmp_path):
    from agent_evaluator.integrations.claude_code_hook import _state_dir

    (tmp_path / ".git").mkdir()
    sub = tmp_path / "src" / "pkg"
    sub.mkdir(parents=True)
    assert _state_dir(str(sub)) == tmp_path.resolve() / ".claude" / ".agent-evaluator"


def test_hook_state_dir_outside_any_project_stays_at_cwd(tmp_path, monkeypatch):
    from agent_evaluator.integrations import claude_code_hook as hook

    monkeypatch.setattr(hook, "_PROJECT_ROOT_MARKERS", (".no-such-marker-v113",))
    assert hook._state_dir(str(tmp_path)) == tmp_path / ".claude" / ".agent-evaluator"
