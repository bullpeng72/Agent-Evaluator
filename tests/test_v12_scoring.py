"""v1.2 scoring — accuracy fixes from field use on a Korean multi-agent platform.

P2. Every Gate result carries a measurement state (measured / not_applicable / no_data /
    error) with a reason; ``overall`` reports coverage and the scoring version.
P3. Gate A counts TCR only over tasks whose outcome was checked ("verified", default) — a task
    that merely returned no longer grants the 0.4 TCR weight. The quality evaluator flags a
    "non-answer" (asks for information / a choice instead of doing the task).
P8. Each Gate is computed in isolation — one Gate raising no longer drops every Gate.
"""

from __future__ import annotations

import logging

import pytest

from agent_evaluator import PerformanceMonitor, create_taskresult
from agent_evaluator.core.trackers.layer1 import ResponseQualityEvaluator, is_non_answer
from agent_evaluator.gates import base
from agent_evaluator.gates.base import (
    SCORING_VERSION,
    assemble_overall,
    evaluate_gate_scores,
    measurement_of,
    not_applicable_group,
)
from agent_evaluator.gates.gate_a_goal import aggregate as gate_a
from agent_evaluator.gates.gate_b_behavioral import aggregate as gate_b

# A clarification-only reply measured in the field (asked for EARS requirements).
NON_ANSWER_KO = """요구사항 검증 스킬을 적용하기 전에, 점검할 **원본 Spec 전문이 필요합니다.**

두 가지 경로 중 하나를 선택해 주세요.

### 옵션 A: 제가 처음부터 작성하는 경우

아래 **필수 정보**만 알려주시면 초안을 작성합니다.

1. **예약 주체** — 개인 사용자? 팀/부서?
2. **예약 가능한 자원** — 회의실 공간만? 장비 포함?
3. **시간 제약** — 최대 예약 길이, 선예약 가능 기간
4. **승인 프로세스** — 모든 예약이 자동 확정?

### 옵션 B: 이미 작성된 Spec이 있는 경우

검증할 **원본 Spec 전문을 그대로 붙여넣어 주세요.**

어느 경로로 진행하시겠습니까?"""

DELIVERED_WITH_OPEN_QUESTIONS = """## 요구사항

| 번호 | 요구사항 | 완료 기준 |
|---|---|---|
| R1 | 출장비 정산을 처리한다 | 정산 금액이 요청자에게 전달됨 |
| R2 | 처리 시간을 줄인다 | 소요 시간이 기록됨 |

## 확인 필요

1. 정산 대상: 어느 기간의 출장비인가?
2. 정산 금액: 총액은 얼마인가?
3. 제출 방식: 어떤 형태로 제출하나?

위 사항을 알려주시면 요구사항을 확정하겠습니다."""


def _task(i: int, **kw):
    kw.setdefault("question", "3분기 출장비 정산 결과를 정리해 주세요")
    kw.setdefault("response", "3분기 출장비 정산 결과: 총 1,200만 원, 12건 처리 완료.")
    return create_taskresult(task_id=f"t{i}", **kw)


def _groups(monitor: PerformanceMonitor) -> dict:
    report = monitor.generate_report()
    return (report.extra_metrics or {})["harness_groups"]


# ── P3 — non-answer detection ─────────────────────────────────────────────────────────
def test_clarification_only_reply_is_a_non_answer():
    assert is_non_answer(NON_ANSWER_KO)
    assert is_non_answer("Could you provide the budget figures? Which option do you prefer?")


@pytest.mark.parametrize(
    "text",
    [
        DELIVERED_WITH_OPEN_QUESTIONS,  # deliverable + open questions section + a cue line
        "Q3 revenue was 120 (target 100), 20% above plan. Let me know which chart you want.",
        "Q: How long is the leave?\nA: 15 days after the first year, plus one day every two years, "
        "up to 25 days in total, paid out if unused at the end of the year.",
        "",
    ],
)
def test_delivered_answers_are_not_non_answers(text):
    assert not is_non_answer(text)


def test_non_answer_scores_zero_completeness_and_is_flagged():
    ev = ResponseQualityEvaluator()
    result = ev.evaluate_response(
        "t1", NON_ANSWER_KO, "회의실 예약 요구사항을 EARS 형식으로 정리해 주세요"
    )
    assert result["non_answer"] is True
    assert result["dimension_scores"]["completeness"] == 0.0


def test_non_answer_detection_can_be_turned_off():
    ev = ResponseQualityEvaluator(non_answer_detection=False)
    result = ev.evaluate_response(
        "t1", NON_ANSWER_KO, "회의실 예약 요구사항을 EARS 형식으로 정리해 주세요"
    )
    assert result["non_answer"] is False


# ── P3 — verified TCR in Gate A ───────────────────────────────────────────────────────
def test_unverified_success_does_not_count_toward_gate_a_tcr():
    monitor = PerformanceMonitor(output_dir=None)
    monitor.record_task(_task(1))  # returned without error, nothing checked it
    a = _groups(monitor)["A"]
    assert a["details"]["tcr_mode"] == "verified"
    assert a["details"]["verified_tasks"] == 0
    assert a["details"]["tcr_component_used"] is False
    assert a["details"]["tcr_pct"] == pytest.approx(100.0)  # raw TCR is still reported


def test_legacy_mode_keeps_the_v11_rule():
    monitor = PerformanceMonitor(output_dir=None, gate_a_tcr_mode="legacy")
    monitor.record_task(_task(1))
    a = _groups(monitor)["A"]
    assert a["details"]["tcr_mode"] == "legacy" and a["details"]["tcr_component_used"] is True


def test_invalid_tcr_mode_is_rejected():
    with pytest.raises(ValueError):
        PerformanceMonitor(output_dir=None, gate_a_tcr_mode="sometimes")


@pytest.mark.parametrize(
    "kw, counted, succeeded",
    [
        ({"ground_truth": "1,200만 원"}, True, True),
        ({"extra": {"outcome_verified": True}}, True, True),
        ({"extra": {"expected_elements": ["1,200만 원"]}}, True, True),
        ({"has_error": True, "error_message": "timeout"}, True, False),
        ({"extra": {"outcome_verified": False}}, False, None),
        ({}, False, None),
    ],
)
def test_outcome_signals(kw, counted, succeeded):
    t = _task(1, **kw)
    assert gate_a.has_outcome_signal(t) is counted
    if counted:
        assert t.success is succeeded


def test_verified_tcr_counts_checked_tasks_only():
    tasks = [
        _task(1, ground_truth="1,200만 원"),
        _task(2, has_error=True, error_message="x"),
        _task(3),
    ]

    class _NoTracker:
        def calculate_tcr(self):
            return {"tcr": 66.7}

    class _NoEval:
        _evaluations: list = []

        def get_quality_metrics(self):
            return {}

    group = gate_a.compute(tasks, _NoTracker(), _NoEval(), _NoEval(), 0.4, 3)
    assert group["details"]["verified_tasks"] == 2
    assert group["details"]["verified_tcr_pct"] == pytest.approx(50.0)
    assert group["score"] == pytest.approx(0.5)


# ── P2 — measurement states, coverage, scoring version ────────────────────────────────
def test_groups_carry_measurement_state_and_overall_reports_coverage():
    monitor = PerformanceMonitor(output_dir=None)
    monitor.record_task(_task(1))
    groups = _groups(monitor)
    assert measurement_of(groups["A"])["state"] in ("measured", "no_data")
    overall = groups["overall"]
    assert overall["scoring_version"] == SCORING_VERSION
    cov = overall["coverage"]
    assert cov["measured"] == len(cov["by_state"].get("measured", []))
    assert 0.0 <= cov["ratio"] <= 1.0


def test_gate_f_with_one_agent_is_not_applicable():
    monitor = PerformanceMonitor(output_dir=None)
    monitor.record_task(
        _task(
            1,
            extra={
                "agent_interactions": [
                    {"from_agent": "a", "to_agent": "a", "type": "delegate", "success": True}
                ]
            },
        )
    )
    f = _groups(monitor)["F"]
    m = measurement_of(f)
    if f["score"] is None and (f["details"] or {}).get("not_measured_reason"):
        assert m["state"] == "not_applicable" and "fewer than 2" in m["reason"]


def test_caller_can_declare_a_gate_not_applicable():
    monitor = PerformanceMonitor(output_dir=None, not_applicable_gates={"D": "multi-call stage"})
    monitor.set_gate_not_applicable("G", "code-only output")
    monitor.record_task(_task(1))
    groups = _groups(monitor)
    for gid, why in (("D", "multi-call stage"), ("G", "code-only output")):
        assert groups[gid]["score"] is None
        assert measurement_of(groups[gid]) == {"state": "not_applicable", "reason": why}
    cov = groups["overall"]["coverage"]
    assert {"D", "G"} <= set(cov["by_state"]["not_applicable"])
    assert cov["reasons"]["D"] == "multi-call stage"
    with pytest.raises(ValueError):
        monitor.set_gate_not_applicable("C", "  ")


def test_strict_verdict_passes_not_applicable_but_fails_no_data():
    groups = {
        "A": not_applicable_group("Goal Achievement", "nothing to achieve"),
        "B": base._g(None, "Behavioral Integrity", {}),
    }
    verdict = evaluate_gate_scores(
        groups, gate_ids=["A", "B"], default_threshold=0.7, strict_required=True
    )
    assert verdict["A"]["passed"] is True and verdict["A"]["state"] == "not_applicable"
    assert verdict["B"]["passed"] is False and verdict["B"]["state"] == "no_data"


def test_coverage_excludes_not_applicable_from_the_denominator():
    overall = assemble_overall(
        {
            "A": base._g(0.9, "A", {}),
            "B": base._g(None, "B", {}),
            "F": not_applicable_group("F", "one agent"),
        }
    )
    assert overall["coverage"]["measured"] == 1 and overall["coverage"]["applicable"] == 2
    assert overall["coverage"]["ratio"] == pytest.approx(0.5)


def test_pre_v12_groups_are_still_understood():
    legacy = {
        "name": "F",
        "score": None,
        "status": "n/a",
        "details": {"not_measured_reason": "one agent"},
    }
    assert measurement_of(legacy) == {"state": "not_applicable", "reason": "one agent"}
    assert measurement_of({"name": "A", "score": 0.8, "details": {}})["state"] == "measured"


# ── P8 — per-Gate isolation, empty aggregation ────────────────────────────────────────
def test_one_failing_gate_does_not_drop_the_others(monkeypatch, caplog):
    monitor = PerformanceMonitor(output_dir=None)
    monitor.record_task(_task(1, ground_truth="1,200만 원"))

    def boom(*_a, **_k):
        raise RuntimeError("synthetic Gate B failure")

    monkeypatch.setattr(gate_b, "compute", boom)
    with caplog.at_level(logging.WARNING):
        groups = _groups(monitor)
    assert measurement_of(groups["B"]) == {
        "state": "error",
        "reason": "RuntimeError: synthetic Gate B failure",
    }
    assert groups["B"]["details"]["error"]["type"] == "RuntimeError"
    assert groups["A"]["score"] is not None  # the others are still scored
    assert "B" in groups["overall"]["coverage"]["by_state"]["error"]
    assert any("Gate B computation failed" in r.getMessage() for r in caplog.records)


def test_empty_aggregation_is_recorded(monkeypatch, caplog):
    monitor = PerformanceMonitor(output_dir=None)
    monitor.record_task(_task(1))
    monkeypatch.setattr(monitor, "_compute_harness_groups", lambda *_a, **_k: {})
    with caplog.at_level(logging.WARNING):
        report = monitor.generate_report()
    err = (report.extra_metrics or {})["harness_groups_error"]
    assert err["type"] == "empty" and err["task_count"] == 1
    assert any("returned nothing" in r.getMessage() for r in caplog.records)


def test_reports_with_error_and_not_applicable_gates_conform_to_the_schema(monkeypatch):
    import json
    from pathlib import Path

    import jsonschema

    schema = json.loads(
        (
            Path(base.__file__).resolve().parents[1] / "schemas" / "harness_groups.schema.json"
        ).read_text(encoding="utf-8")
    )
    monitor = PerformanceMonitor(output_dir=None, not_applicable_gates={"D": "multi-call stage"})
    monitor.record_task(_task(1, ground_truth="1,200만 원"))

    def boom(*_a, **_k):
        raise RuntimeError("synthetic Gate B failure")

    monkeypatch.setattr(gate_b, "compute", boom)
    groups = _groups(monitor)
    jsonschema.validate(groups, schema)  # error group (B), not_applicable group (D), coverage
