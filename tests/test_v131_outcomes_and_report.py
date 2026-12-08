"""v1.3.1 — warnings vs people's decisions, a leaner single-output report, scorer disclosure."""

from __future__ import annotations

import html as _html
import re
import warnings

from agent_evaluator import PerformanceMonitor
from agent_evaluator import agent_eval as _deco
from agent_evaluator.outcomes import OutcomeLabel, finding_accuracy
from agent_evaluator.reporting.comprehensive_report import generate_comprehensive_html_report
from agent_evaluator.task_transforms import _copy, _extra

ANSWER = "3분기 출장비 총액은 1,200만 원이고 건수는 12건입니다. 정산 기준에 따라 집계했기 때문에 확정값입니다."


def _monitor(tmp_path, output=ANSWER, **kw):
    m = PerformanceMonitor(
        output_dir=str(tmp_path), output_checks=True, gate_c_include_sla=False, **kw
    )

    @_deco(m, task_type="qa", question_arg="question")
    def run(question):
        return output

    run("3분기 출장비 총액과 건수를 알려줘")
    return m


def _text(page: str) -> str:
    return _html.unescape(" ".join(re.sub(r"<[^>]+>", " ", page).split()))


# ---------- finding_accuracy ----------


def test_false_warning_and_missed_problem_rates():
    labels = [
        OutcomeLabel("a1", "pass", ["gate_d"]),
        OutcomeLabel("a2", "pass", []),
        OutcomeLabel("a3", "pass", []),
        OutcomeLabel("a4", "pass", ["gate_d", "format_slide_count"]),
        OutcomeLabel("r1", "fail", ["output_off_topic"]),
        OutcomeLabel("r2", "fail", [], reason="wrong total"),
        OutcomeLabel("x", "unknown", ["gate_a"]),
    ]
    r = finding_accuracy(labels)
    assert (r["samples"], r["approved"], r["rejected"]) == (6, 4, 2)
    assert r["false_warning_rate"] == 0.5 and r["missed_problem_rate"] == 0.5
    assert r["by_code"]["gate_d"] == {
        "shown": 2,
        "on_approved": 2,
        "on_rejected": 0,
        "precision": 0.0,
    }
    assert r["by_code"]["output_off_topic"]["precision"] == 1.0
    assert r["missed_problems"] == [{"run_id": "r2", "reason": "wrong total", "source": "approval"}]
    assert r["enough"] is False  # fewer than MIN_SAMPLES


def test_perfect_agreement_and_one_class_kappa():
    labels = [OutcomeLabel(f"p{i}", "pass") for i in range(6)] + [
        OutcomeLabel(f"f{i}", "fail", ["gate_a"]) for i in range(6)
    ]
    r = finding_accuracy(labels)
    assert (
        r["kappa"] == 1.0
        and r["false_warning_rate"] == 0.0
        and r["missed_problem_rate"] == 0.0
        and r["enough"]
    )
    assert finding_accuracy([OutcomeLabel("p", "pass")])["kappa"] is None
    assert finding_accuracy([])["false_warning_rate"] is None


# ---------- leaner single-output report ----------


def test_single_report_leaves_out_eval_set_sections_and_is_small(tmp_path):
    page = generate_comprehensive_html_report(
        _monitor(tmp_path), mode="single", targets={"gate_default": 0.7, "gates": {}}
    )
    for sid in (
        "design-contract",
        "uncertainty-budget",
        "recommendations",
        "diagnosis",
        "conclusion",
    ):
        assert f'id="{sid}"' not in page, sid
    assert (
        'id="gate-b"' not in page and 'id="gate-a"' in page
    )  # unmeasured Gates only in the findings card
    assert len(page.encode()) < 36_000, len(page.encode())  # was ~51 KB in 1.3.0
    assert (
        "function addCopy" not in page and "hashchange" in page
    )  # small script: open the section a link points to


def test_evalset_report_keeps_its_sections(tmp_path):
    page = generate_comprehensive_html_report(_monitor(tmp_path))
    assert 'id="conclusion"' in page and 'id="gate-b"' in page and "function addCopy" in page


# ---------- scorer disclosure and scoring version ----------


def test_scoring_version_marks_output_checks(tmp_path):
    hg = _monitor(tmp_path).generate_report().extra_metrics["harness_groups"]
    assert hg["overall"]["scoring_version"].endswith("+output_checks")
    plain = PerformanceMonitor(output_dir=str(tmp_path / "plain"))

    @_deco(plain, task_type="qa", question_arg="question")
    def run(question):
        return ANSWER

    run("질문")
    assert (
        "+"
        not in plain.generate_report().extra_metrics["harness_groups"]["overall"]["scoring_version"]
    )


def test_report_names_the_scorer_and_warns_on_self_judging(tmp_path):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        m = _monitor(
            tmp_path,
            enable_llm_judge=True,
            judge_model="qwen:35b",
            judge_call_fn=lambda s, u, model: (
                '{"scores": {"explainability": 4}, "reasoning": "ok"}'
            ),
            pre_record=[lambda t, o: _copy(t, extra={**_extra(t), "output_model": "qwen:35b"})],
        )
    text = _text(generate_comprehensive_html_report(m, mode="single"))
    assert "Scored by Agent-Evaluator" in text and "LLM judge qwen:35b" in text
    assert "The judge model also wrote this output" in text
    other = _text(generate_comprehensive_html_report(_monitor(tmp_path / "o"), mode="single"))
    assert "rule-based checks only" in other and "also wrote this output" not in other


# ---------- scorecard from stored evaluations ----------


def test_scorecard_uses_the_newest_rules_and_measured_runs_only():
    from agent_evaluator.scorecard import EvalRecord, scorecard

    def rec(i, a, d=None, version="1.2+output_checks"):
        gates = {"A": {"score": a, "passed": a >= 0.7}, "F": {"score": None, "not_measured": True}}
        if d is not None:
            gates["D"] = {"score": d, "passed": d >= 0.7}
        return EvalRecord(
            run_id=f"r{i}", gates=gates, scoring_version=version, at=f"2026-12-0{i}", tcr=1.0
        )

    records = [
        rec(1, 0.5),
        rec(2, 0.6, 0.9),
        rec(3, 0.9),
        rec(4, 0.8),
        rec(5, 0.9, 0.2),
        rec(6, 1.0),
        rec(7, 0.1, version="1.2"),
    ]
    card = scorecard(records)
    assert card["samples"] == 6 and card["excluded_other_versions"] == 1
    assert card["scoring_version"] == "1.2+output_checks"
    assert card["gate_averages"]["A"] == round((0.5 + 0.6 + 0.9 + 0.8 + 0.9 + 1.0) / 6, 4)
    assert card["gate_averages"]["F"] is None and card["gate_samples"]["D"] == 2
    assert card["pass_rate"] == 0.5  # r3, r4, r6 pass; r5 fails on D
    low, high = card["pass_rate_ci"]
    assert 0.0 < low < 0.5 < high < 1.0
    assert card["trend"] == {
        "earlier": round(1 / 3, 4),
        "recent": round(2 / 3, 4),
        "change": round(1 / 3, 4),
    }
    assert scorecard([])["samples"] == 0 and scorecard([])["pass_rate"] is None


def test_scorecard_reads_harness_group_shape_too():
    from agent_evaluator.scorecard import EvalRecord, scorecard

    card = scorecard(
        [
            EvalRecord(
                "x", {"A": {"score": 0.9, "status": "pass"}, "G": {"score": None, "status": "n/a"}}
            )
        ]
    )
    assert card["pass_rate"] == 1.0 and card["gate_averages"]["G"] is None and card["trend"] is None


def test_with_output_model_records_the_writer(tmp_path):
    from agent_evaluator.task_transforms import with_output_model

    m = _monitor(tmp_path, pre_record=[lambda t, o: with_output_model(t, "gpt-x")])
    assert m.tasks[-1].extra["output_model"] == "gpt-x"
    assert with_output_model(m.tasks[-1], None) is m.tasks[-1]
