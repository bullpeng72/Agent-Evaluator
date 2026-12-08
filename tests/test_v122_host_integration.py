"""v1.2.2 — host integration without workarounds, and a Korean business golden set.

Found by running the SDK inside a production Korean human/AI work platform (HAIR-Platform), which
had to replace ``record_task``, rebuild frozen ``TaskResult``s, mutate ``token_tracker.pricing`` and
wrap ``utils.targets.load_targets`` to get usable results. Each test pins the official replacement.
"""
from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path

import pytest

from agent_evaluator import PerformanceMonitor, agent_eval
from agent_evaluator.gates.gate_d_performance.configs import SLAConfig
from agent_evaluator.reporting import comprehensive_report as cr
from agent_evaluator.reporting.comprehensive_report import generate_comprehensive_html_report
from agent_evaluator.task_transforms import (
    UNKNOWN_PRICING,
    with_outcome,
    with_pricing,
    with_scoring_text,
    with_sla_class,
)

ANSWER = "3분기 출장비 총액은 1,200만 원이고 건수는 12건입니다. 정산 기준에 따라 집계했기 때문에 확정값입니다."


def _run(tmp_path, *, output=ANSWER, question="3분기 출장비 총액과 건수를 알려줘", **monitor_kw):
    m = PerformanceMonitor(output_dir=str(tmp_path), **monitor_kw)

    @agent_eval(m, task_type="qa", question_arg="question", sla=SLAConfig(p95_ms=30000, p99_ms=60000))
    def run(question):
        return output

    run(question)
    return m


def _text(html: str) -> str:
    import html as _html

    return _html.unescape(" ".join(re.sub(r"<[^>]+>", " ", re.sub(r"<style.*?</style>|<script.*?</script>", " ",
                                                    html, flags=re.S)).split()))


# ---------- pre_record hooks + task_transforms ----------

def test_pre_record_hook_transforms_the_task_and_edits_record_options(tmp_path):
    seen = {}

    def prepare(task, options):
        seen["options"] = dict(options)
        options["expected_elements"] = ["1,200만 원", "12건"]
        return with_outcome(with_scoring_text(task, "보이는 글 " + task.response), verified=True)

    m = _run(tmp_path, pre_record=[prepare])
    task = m.tasks[-1]
    assert task.response.startswith("보이는 글 ") and task.extra["outcome_verified"] is True
    assert task.extra["raw_response_chars"] == len(ANSWER)
    assert set(seen["options"]) == {"ground_truth", "context", "expected_elements"}


def test_add_pre_record_and_hooks_run_in_order(tmp_path):
    order = []
    m = PerformanceMonitor(output_dir=str(tmp_path), pre_record=[lambda t, o: order.append(1)])
    m.add_pre_record(lambda t, o: order.append(2))

    @agent_eval(m, task_type="qa", question_arg="question")
    def run(question):
        return ANSWER

    run("질문")
    assert order == [1, 2]  # a hook returning None keeps the task unchanged


def test_transforms_never_mutate_the_frozen_task(tmp_path):
    m = _run(tmp_path)
    task = m.tasks[-1]
    before = dict(task.extra or {})
    with_pricing(with_outcome(with_sla_class(task, "local_model"), verified=False, success=False), UNKNOWN_PRICING)
    assert (task.extra or {}) == before
    with pytest.raises(ValueError):
        with_pricing(task, {"input": 1.0})


def test_sla_class_regrades_latency():
    from agent_evaluator import create_taskresult

    task = create_taskresult(task_id="t", question="q", response="r", execution_time=45.0)
    graded = with_sla_class(task, "local_model")
    assert graded.extra["sla"]["_config"]["p95_ms"] == 60000.0 and graded.extra["sla"]["latency_ok"] is True
    assert with_sla_class(task, None) is task


# ---------- pricing ----------

def test_unknown_pricing_is_not_costed(tmp_path):
    m = _run(tmp_path, pre_record=[lambda t, o: with_pricing(t, UNKNOWN_PRICING)])
    stats = m.token_tracker.get_usage_stats()
    assert stats["unpriced_tasks"] == 1 and stats["cost_known"] is False and stats["total_cost"] == 0.0


def test_per_task_pricing_overrides_the_default(tmp_path):
    m = _run(tmp_path, pre_record=[lambda t, o: with_pricing(t, {"input": 0.0, "output": 0.0})])
    stats = m.token_tracker.get_usage_stats()
    assert stats["total_cost"] == 0.0 and stats["cost_known"] is True and stats["unpriced_tasks"] == 0


# ---------- Gate C without the SLA term ----------

def test_gate_c_can_leave_latency_to_gate_d(tmp_path):
    slow = lambda t, o: with_sla_class(t, "single_call")  # noqa: E731

    def c_score(include):
        m = PerformanceMonitor(output_dir=str(tmp_path / str(include)), pre_record=[slow, _slow],
                               gate_c_include_sla=include)

        @agent_eval(m, task_type="qa", question_arg="question")
        def run(question):
            return ANSWER

        run("3분기 출장비 총액과 건수를 알려줘")
        return m.generate_report().extra_metrics["harness_groups"]["C"]

    with_sla, without = c_score(True), c_score(False)
    assert with_sla["details"]["sla_breach_rate"] == 1.0 and without["details"]["sla_breach_rate"] == 1.0
    assert without["score"] > with_sla["score"]


def _slow(task, options):
    import dataclasses

    return with_sla_class(dataclasses.replace(task, execution_time=40.0), "single_call")


# ---------- report ----------

def test_report_targets_and_single_mode(tmp_path):
    # 2 s latency so Gate D (where the cost line lives) is measured — since v1.3.1 single-output
    # reports leave out the sections of Gates that were not measured
    m = _run(tmp_path, pre_record=[lambda t, o: with_pricing(dataclasses.replace(t, execution_time=2.0),
                                                             UNKNOWN_PRICING)])
    single = _text(generate_comprehensive_html_report(
        m, targets={"gate_default": 0.7, "gates": {"G": 0.5}, "note": "the platform criteria"}, mode="single"))
    assert "Measured against the platform criteria (G>=0.5)" in single
    assert ".aoo/targets.json" not in single
    for gone in ("Ready to ship", "Not deployment-ready", "worktree", "agent-eval ", "Freshness"):
        assert gone not in single, gone
    assert "No issues found in this output" in single or "Review this output" in single
    assert "Deployment-ready" not in single and "CONFIDENCE" not in single
    assert "Total Cost unknown" in single and "Cost per successful task" not in single
    assert "Accuracy: not measured" in single and "low accuracy" not in single
    assert cr._REPORT_MODE.get() == "evalset" and cr._HOST_TARGETS.get() is None  # reset after the call
    with pytest.raises(ValueError):
        generate_comprehensive_html_report(m, mode="other")


def test_evalset_report_keeps_its_sections(tmp_path):
    full = _text(generate_comprehensive_html_report(_run(tmp_path)))
    assert "Freshness" in full and ("Ready to ship" in full or "Not ready" in full or "Borderline" in full)


def test_gate_d_formula_shows_the_bar_actually_used(tmp_path):
    m = _run(tmp_path, pre_record=[_slow_local])
    d = m.generate_report().extra_metrics["harness_groups"]["D"]
    assert d["details"]["p95_threshold_s"] == 60.0
    text = _text(generate_comprehensive_html_report(m, mode="single"))
    assert "1 − P95/60s" in text and "P95/10s" not in text


def _slow_local(task, options):
    import dataclasses

    return with_sla_class(dataclasses.replace(task, execution_time=30.0), "local_model")


def test_report_fits_a_phone_screen():
    css = cr._build_css()
    assert "@media (max-width:640px)" in css and "overflow-x:auto" in css


# ---------- Korean business golden set (v1.2.2 baseline) ----------
# 15 outputs from a production Korean platform, labelled good / bad by a person. The cases the SDK
# already judges right are pinned; the known gaps are strict xfails — a future fix makes them XPASS,
# which fails the run until they are moved into PINNED (so a regression can never hide).

GOLDEN = json.loads((Path(__file__).parent / "data" / "golden_ko_business.json").read_text())
PINNED = {"good_kb_travel": "pass", "good_data_monthly": "pass", "good_finance_budget": "pass",
          "good_sales_report": "pass", "good_team_achievement": "pass", "bad_off_topic": "fail",
          "bad_refusal": "fail", "bad_loop": "fail", "bad_english": "fail"}
KNOWN_GAPS = {  # target verdict → why it is wrong today (v1.3.0 work)
    "good_html_deck": ("pass", "HTML deck scored on keyword overlap — needs output-type profiles"),
    "bad_truncated_deck": ("fail", "a truncated deck only warns — needs structural completeness"),
    "bad_empty": ("fail", "an empty answer is n/a, not a verified failure"),
    "bad_work_notes": ("fail", "a work-in-progress note passes as an answer"),
    "bad_wrong_rate": ("fail", "a wrong figure needs evidence grounding, not keyword overlap"),
}


def _gate_a(case, tmp_path):
    m = _run(tmp_path / case["id"], output=case["output"], question=case["request"])
    a = m.generate_report().extra_metrics["harness_groups"]["A"]
    state = (a.get("measurement") or {}).get("state")
    return "n/a" if state not in (None, "measured") else (a.get("gate") or a.get("status"))


@pytest.mark.parametrize("case", [c for c in GOLDEN if c["id"] in PINNED], ids=lambda c: c["id"])
def test_golden_pinned_verdicts(case, tmp_path):
    assert _gate_a(case, tmp_path) == PINNED[case["id"]]


@pytest.mark.parametrize("case", [c for c in GOLDEN if c["id"] in KNOWN_GAPS], ids=lambda c: c["id"])
def test_golden_known_gaps(case, tmp_path, request):
    target, why = KNOWN_GAPS[case["id"]]
    request.applymarker(pytest.mark.xfail(strict=True, reason=why))
    assert _gate_a(case, tmp_path) == target


def test_golden_set_is_fully_classified():
    ids = {c["id"] for c in GOLDEN}
    # bad_wrong_numbers: Gate A does not check facts by design — the evidence-grounding check does
    assert ids == set(PINNED) | set(KNOWN_GAPS) | {"bad_wrong_numbers"}
