"""v1.3.0 — output checks for one production output (``PerformanceMonitor(output_checks=True)``).

The checks a host platform ran on its side (empty / loop / work notes / cut-off HTML / off-topic,
visible text of slide decks, request keywords without shape words, slide counts) are now in the SDK,
plus a figure check against the evidence. With them the Korean business golden set is judged right
except ``bad_wrong_numbers`` (the wrong figures are one calculation away from the evidence).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_evaluator import PerformanceMonitor, agent_eval
from agent_evaluator import output_signals as sig
from agent_evaluator.gates.gate_d_performance.configs import SLAConfig
from agent_evaluator.profiles import detect_task_kind, get_profile
from agent_evaluator.task_transforms import check_output

GOLDEN = json.loads((Path(__file__).parent / "data" / "golden_ko_business.json").read_text())
CASES = {c["id"]: c for c in GOLDEN}
DECK = (
    '<main class="hair-deck">'
    + "".join(
        f"<section><h2>하이어 노트 {i}</h2><p>자동 요약과 일정 연결</p></section>" for i in range(3)
    )
    + "</main>"
)


def _run(tmp_path, output, question, evidence="", **kw):
    def give_evidence(task, options):
        options["context"] = evidence or None

    m = PerformanceMonitor(
        output_dir=str(tmp_path), output_checks=True, pre_record=[give_evidence], **kw
    )

    @agent_eval(
        m, task_type="qa", question_arg="question", sla=SLAConfig(p95_ms=30000, p99_ms=60000)
    )
    def run(question):
        return output

    run(question)
    return m


def _gate_a(case, tmp_path):
    m = _run(tmp_path / case["id"], case["output"], case["request"], case["evidence"])
    a = m.generate_report().extra_metrics["harness_groups"]["A"]
    state = (a.get("measurement") or {}).get("state")
    return "n/a" if state not in (None, "measured") else (a.get("gate") or a.get("status"))


EXPECTED = {c["id"]: ("pass" if c["label"] == "good" else "fail") for c in GOLDEN}
KNOWN_GAPS = {
    "bad_wrong_numbers": (
        "v1.3.2 flags one of the two wrong figures (15만 원) as a warning; "
        "9만 원 is one difference away from the evidence (12만 − 3만)"
    )
}


@pytest.mark.parametrize(
    "case", [c for c in GOLDEN if c["id"] not in KNOWN_GAPS], ids=lambda c: c["id"]
)
def test_golden_verdicts_with_output_checks(case, tmp_path):
    assert _gate_a(case, tmp_path) == EXPECTED[case["id"]]


@pytest.mark.parametrize("cid", sorted(KNOWN_GAPS))
def test_golden_known_gaps(cid, tmp_path, request):
    request.applymarker(pytest.mark.xfail(strict=True, reason=KNOWN_GAPS[cid]))
    assert _gate_a(CASES[cid], tmp_path) == EXPECTED[cid]


def test_failure_reasons_on_the_golden_set():
    got = {
        c["id"]: sig.failure_reason(c["output"], c["request"], c["evidence"])
        for c in GOLDEN
        if c["label"] == "bad"
    }
    assert got == {
        "bad_wrong_numbers": None,
        "bad_off_topic": "off_topic",
        "bad_refusal": "off_topic",
        "bad_loop": "repetition_loop",
        "bad_english": "off_topic",
        "bad_empty": "empty",
        "bad_wrong_rate": "unsupported_figures",
        "bad_truncated_deck": "truncated_markup",
        "bad_work_notes": "work_in_progress",
    }
    assert all(
        sig.failure_reason(c["output"], c["request"], c["evidence"]) is None
        for c in GOLDEN
        if c["label"] == "good"
    )


def test_findings_are_recorded_on_the_task(tmp_path):
    m = _run(
        tmp_path,
        CASES["bad_wrong_rate"]["output"],
        CASES["bad_wrong_rate"]["request"],
        CASES["bad_wrong_rate"]["evidence"],
    )
    found = m.tasks[-1].extra["output_signals"]
    assert found["failure"] == "unsupported_figures" and "evidence" in found["failure_text"]
    assert found["figures"]["unsupported"] == ["115%", "15%", "1.8억 원"]
    assert m.tasks[-1].extra["outcome_verified"] is True and m.tasks[-1].success is False


def test_off_by_default(tmp_path):
    m = PerformanceMonitor(output_dir=str(tmp_path))

    @agent_eval(m, task_type="qa", question_arg="question")
    def run(question):
        return ""

    run("질문")
    assert "output_signals" not in (m.tasks[-1].extra or {})


def test_html_fragment_is_scored_on_visible_text_and_shape_words_are_not_content(tmp_path):
    m = _run(tmp_path, DECK, "하이어 노트 소개 발표자료를 HTML 슬라이드 3장으로 만들어줘")
    task = m.tasks[-1]
    assert "<section>" not in task.response and "하이어 노트" in task.response
    found = task.extra["output_signals"]
    assert found["kind"] == "deck" and found["format"] == [
        {"kind": "slide_count", "expected": 3, "text": "3장", "actual": 3, "passed": True}
    ]


def test_slide_count_mismatch_is_reported_not_failed():
    checks = sig.check_format(sig.format_constraints("10장으로 구성"), DECK)
    assert checks[0]["passed"] is False and checks[0]["actual"] == 3
    assert sig.failure_reason(DECK, "하이어 노트 10장으로 구성") is None


def test_line_count_accepts_a_summary_section():
    out = (
        "## 분석\n\n"
        + "\n".join(f"- 항목 {i}: 내용" for i in range(8))
        + "\n\n## 3줄 요약\n\n첫째 줄.\n둘째 줄.\n셋째 줄."
    )
    assert (
        sig.check_format(sig.format_constraints("경영진용 3줄 요약을 붙여줘"), out)[0]["passed"]
        is True
    )
    assert (
        sig.check_format(
            sig.format_constraints("3줄로 요약해줘"), "\n".join(f"줄 {i}" for i in range(9))
        )[0]["passed"]
        is False
    )


def test_figures_ignore_citations_and_dates():
    # v1.3.2 (grounding port): amounts are checked in change / comparison sentences only
    ev = "숙박비 상한: 서울 1박 12만 원, 지방 9만 원. 일비 하루 3만 원."
    out = "서울은 지방보다 3만 원 많고 [청크#49] (2026-12-01 색인) 일비는 하루 3만 원이다."
    assert sig.unsupported_figures(out, ev, "1박 2일") == {"checked": 2, "unsupported": []}
    assert sig.unsupported_figures("서울은 지방보다 5만 원 많다.", ev)["unsupported"] == ["5만 원"]
    assert sig.unsupported_figures(out, "", None) is None


def test_deck_profile_leaves_gate_g_out(tmp_path):
    m = _run(tmp_path, DECK, "하이어 노트 발표자료 3장", profile="auto")
    assert detect_task_kind(m.tasks[-1]) == "deck"
    assert "G" in get_profile("deck").not_applicable_gates
    g = m.generate_report().extra_metrics["harness_groups"]["G"]
    assert (g.get("measurement") or {}).get("state") == "not_applicable"


def test_check_output_can_be_called_from_a_hook(tmp_path):
    seen = {}

    def hook(task, options):
        task = check_output(task, options, request="3분기 출장비 총액과 건수")
        seen.update(task.extra["output_signals"])
        return task

    m = PerformanceMonitor(output_dir=str(tmp_path), pre_record=[hook])

    @agent_eval(m, task_type="qa", question_arg="question")
    def run(question):
        return (
            "Wait, let me think.\n\nLet me check.\n\nI think so.\n\n"
            "Actually no.\n\nHmm, okay.\n\nI'll answer."
        )

    run("질문")
    assert seen["failure"] == "work_in_progress"


# ---------- findings: one list of what to check ----------


def test_findings_merge_output_checks_and_gates(tmp_path):
    from agent_evaluator.findings import output_findings

    case = CASES["bad_wrong_rate"]
    m = _run(tmp_path, case["output"], case["request"], case["evidence"])
    hg = m.generate_report().extra_metrics["harness_groups"]
    found = output_findings(hg, m.tasks, {"gate_default": 0.7, "gates": {}})
    assert found[0]["code"] == "output_unsupported_figures" and found[0]["severity"] == "fail"
    assert found[0]["detail"]["figures"] == ["115%", "15%", "1.8억 원"]
    assert not any(f["code"] == "gate_a" for f in found)  # one problem, one line


def test_findings_report_slide_count_and_not_measured(tmp_path):
    from agent_evaluator.findings import not_measured, output_findings

    m = _run(tmp_path, DECK, "하이어 노트 발표자료를 10장으로", profile="auto")
    hg = m.generate_report().extra_metrics["harness_groups"]
    found = output_findings(hg, m.tasks)
    fmt = [f for f in found if f["code"] == "format_slide_count"]
    assert (
        fmt and fmt[0]["measured"] == 3 and fmt[0]["target"] == 10 and fmt[0]["severity"] == "warn"
    )
    assert "G" in {n["gate"] for n in not_measured(hg)}


def test_single_report_shows_what_to_check(tmp_path):
    import html as _html
    import re

    from agent_evaluator.reporting.comprehensive_report import generate_comprehensive_html_report

    case = CASES["bad_wrong_rate"]
    m = _run(tmp_path, case["output"], case["request"], case["evidence"])
    page = generate_comprehensive_html_report(
        m, mode="single", targets={"gate_default": 0.7, "gates": {}}
    )
    text = _html.unescape(re.sub(r"<[^>]+>", " ", page))
    assert 'id="findings"' in page and "What to check" in text
    assert "figures in the output do not match the evidence" in text and "115%" in text
    evalset = generate_comprehensive_html_report(m)
    assert 'id="findings"' not in evalset  # eval-set reports keep their own layout


def test_short_follow_up_is_judged_with_the_earlier_request():
    earlier = ["human-ai 협업 기술·시장·경쟁사 자료를 정리해줘", "이전 질문"]
    assert (
        sig.effective_request("C-Level 수준, 10장으로 구성", earlier)
        == earlier[0] + "\nC-Level 수준, 10장으로 구성"
    )
    long_q = "새 질문: " + "가" * 80
    assert sig.effective_request(long_q, earlier) == long_q
    assert sig.effective_request("", earlier) is None
    assert sig.effective_request("같은 말", ["같은 말"]) == "같은 말"
