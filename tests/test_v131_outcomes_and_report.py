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
    # was ~51 KB in 1.3.0; 1.4.0 adds the measured Gate E section and the marked output preview
    assert len(page.encode()) < 40_000, len(page.encode())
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


# ---------- v1.3.2: grounding, Korean findings, host findings, reason codes, profile aliases ----------


def test_grounding_quotes_and_terms_reach_the_findings(tmp_path):
    from agent_evaluator.findings import output_findings

    evidence = (
        '출장비 규정 제3조는 "국내 출장 일비는 하루 3만 원으로 한다"라고 정한다. 1분기 착수 보고는 팀장이 한다. '
        * 3
        + "발표 노트는 회의 전에 공유한다. 규정은 2026년 1월부터 시행한다. 숙박비 상한은 서울 12만 원이다."
    )
    answer = (
        '규정에 따르면 "국내 출장 일비는 하루 5만 원으로 한다"라고 되어 있다. 1분 착수 보고는 팀장이 한다. '
        "발포 노트는 회의 전에 공유한다."
    )
    m = PerformanceMonitor(
        output_dir=str(tmp_path),
        output_checks=True,
        pre_record=[lambda t, o: o.update(context=evidence)],
    )

    @_deco(m, task_type="qa", question_arg="question")
    def run(question):
        return answer

    run("출장 일비 규정을 알려줘")
    signals = m.tasks[-1].extra["output_signals"]
    assert signals["quotes"]["unsupported"] and signals["terms"]["suspects"]
    codes = {f["code"] for f in output_findings({}, m.tasks, locale="ko")}
    assert {"quotes_unsupported", "terms_suspect"} <= codes


def test_findings_in_korean_with_host_findings():
    from agent_evaluator.findings import output_findings

    hg = {"D": {"score": 0.2, "gate": "fail", "measurement": {"state": "measured"}}}
    host = [
        {
            "code": "test_execution",
            "severity": "fail",
            "title": "실패한 테스트",
            "detail": {"failed": 2},
        },
        {"code": "gate_d", "severity": "warn", "title": "중복"},
    ]  # an SDK code is not repeated
    found = output_findings(hg, [], {"gate_default": 0.7, "gates": {}}, extra=host, locale="ko")
    assert [f["code"] for f in found] == ["gate_d", "test_execution"]
    assert (
        found[0]["title"] == "응답이 기준보다 오래 걸렸습니다" and "응답 시간" in found[0]["help"]
    )
    assert found[1]["detail"] == {"failed": 2} and found[1]["gate"] is None
    import pytest

    with pytest.raises(ValueError):
        output_findings(hg, locale="fr")


def test_reason_codes_and_korean_reasons(tmp_path):
    from agent_evaluator.findings import not_measured

    m = PerformanceMonitor(output_dir=str(tmp_path), output_checks=True, profile="auto")

    @_deco(m, task_type="qa", question_arg="question")
    def run(question):
        return '<main class="d"><section><h2>표지</h2></section><section><h2>본문</h2><p>내용</p></section></main>'

    run("발표자료 2장")
    m.set_gate_not_applicable("F", "the host knows better", reason_code="host")
    hg = m.generate_report().extra_metrics["harness_groups"]
    assert hg["G"]["measurement"]["reason_code"] == "profile:deck"
    nm = {n["gate"]: n for n in not_measured(hg, locale="ko")}
    assert nm["G"]["reason"].startswith("발표자료") and nm["F"]["reason"] == "the host knows better"
    assert nm["F"]["reason_code"] == "host"
    assert all(n["reason_code"] for n in nm.values())


def test_profile_aliases_keep_gate_g_for_short_answers(tmp_path):
    def gate_g_state(**kw):
        m = PerformanceMonitor(output_dir=str(tmp_path / str(len(kw))), profile="auto", **kw)

        @_deco(m, task_type="qa", question_arg="question")
        def run(question):
            return "합계는 12건입니다."

        run("건수는?")
        return m.generate_report().extra_metrics["harness_groups"]["G"]["measurement"]["state"]

    assert gate_g_state() == "not_applicable"  # short message profile leaves G out
    assert gate_g_state(profile_aliases={"message": "qa"}) != "not_applicable"


def test_single_report_shows_host_findings(tmp_path):
    page = generate_comprehensive_html_report(
        _monitor(tmp_path),
        mode="single",
        extra_findings=[
            {"code": "browser_execution", "severity": "fail", "title": "Script error on the page"}
        ],
    )
    assert "Script error on the page" in _text(page)


# ---------- v1.3.2: pipelines, team runs, run info ----------


def test_stage_pass_ratio_and_run_verdict():
    from agent_evaluator.pipeline_runs import StageResult, evaluate_run, stage_pass_ratio

    scores = {
        "A": {"passed": True},
        "D": {"passed": False},
        "G": {"not_measured": True, "passed": False},
        "lexicon_check": {"advisory": True, "passed": False},
    }
    assert stage_pass_ratio(scores) == 0.5 and stage_pass_ratio(scores, include=["A"]) == 1.0
    assert stage_pass_ratio({}) == 1.0
    run = evaluate_run(
        [
            StageResult("요구사항", {"A": {"passed": True}}),
            StageResult("구현", {"A": {"passed": False}, "code_syntax": {"passed": False}}),
            StageResult(
                "구현", {"A": {"passed": True}, "code_syntax": {"passed": True}}, attempt=2
            ),
            StageResult("검증", {"A": {"passed": True}, "D": {"passed": False}}, include=["A"]),
        ]
    )
    assert run["passed"] is True and run["first_failing_stage"] == "구현" and run["reworks"] == 1
    assert run["stages"][1]["failing"] == ["A", "code_syntax"] and run["still_failing"] == []
    stuck = evaluate_run([StageResult("작성", {"A": {"passed": False}}, threshold=1.0)])
    assert stuck["passed"] is False and stuck["still_failing"] == ["작성"]
    assert evaluate_run([])["passed"] is False


def test_team_run_with_one_agent_is_not_applicable(tmp_path):
    from agent_evaluator import EvalMetadata

    m = PerformanceMonitor(output_dir=str(tmp_path))

    @_deco(m, task_type="qa", question_arg="question")
    def run(question):
        return ANSWER, EvalMetadata(extra={"team_run": True}, agent_interactions=[])

    run("질문")
    f = m.generate_report().extra_metrics["harness_groups"]["F"]
    assert (
        f["measurement"]["state"] == "not_applicable"
        and f["measurement"]["reason_code"] == "single_agent"
    )


def test_run_info_picks_the_latency_class(tmp_path):
    from agent_evaluator.task_transforms import sla_class_for_run, with_run_info

    assert sla_class_for_run(multi_step=True, local_only=True) == "long_running"
    assert sla_class_for_run(local_only=True) == "local_model"
    assert sla_class_for_run(calls=3) == "multi_call" and sla_class_for_run() == "single_call"
    m = _monitor(tmp_path, pre_record=[lambda t, o: with_run_info(t, calls=2, local_only=True)])
    info = m.tasks[-1].extra["run_info"]
    assert (
        info["sla_class"] == "local_model"
        and m.tasks[-1].extra["sla"]["_config"]["sla_class"] == "local_model"
    )
    kept = with_run_info(m.tasks[-1], local_only=True, sla_class="single_call")
    assert kept.extra["run_info"]["sla_class"] == "single_call"
    plain = with_run_info(m.tasks[-1], calls=1, plain_class=None)
    assert (
        plain.extra["run_info"]["sla_class"] is None
        and sla_class_for_run(calls=3, plain_class=None) is None
    )


def test_team_run_counts_only_agents_that_did_work(tmp_path):
    from agent_evaluator import EvalMetadata

    def gate_f(interactions):
        m = PerformanceMonitor(output_dir=str(tmp_path / str(len(interactions))))

        @_deco(m, task_type="qa", question_arg="question")
        def run(question):
            return ANSWER, EvalMetadata(extra={"team_run": True}, agent_interactions=interactions)

        run("질문")
        return m.generate_report().extra_metrics["harness_groups"]["F"]

    one = gate_f(
        [{"from_agent": "작성", "to_agent": "final", "type": "task_completion", "success": True}]
    )
    assert one["measurement"]["reason_code"] == "single_agent" and one["score"] is None
    two = gate_f(
        [
            {"from_agent": "기획", "to_agent": "검토", "type": "handoff", "success": True},
            {"from_agent": "검토", "to_agent": "final", "type": "task_completion", "success": True},
        ]
    )
    assert two["measurement"]["state"] != "not_applicable"


# ---------- v1.3.3: one rule for stored checks, stored-shape output checks, failure streaks ----------


def test_check_status_and_findings_on_stored_checks():
    from agent_evaluator.findings import check_findings, check_status, check_texts

    checks = {
        "A": {"score": 0.65, "status": "warn", "passed": False},
        "C": {"score": 1.0, "status": "pass", "passed": True},
        "G": {"score": None, "status": "not_measured", "passed": False, "not_measured": True},
        "numeric_grounding": {
            "score": 0.5,
            "status": "warn",
            "passed": False,
            "unsupported": [{"text": "115%"}],
        },
        "review_verdict": {"passed": True, "conditional": True, "note": "표를 고칠 것"},
        "lexicon_check": {
            "advisory": True,
            "status": "warn",
            "passed": True,
            "words": [{"word": "발포"}],
        },
        "checker_crosscheck": {"status": "warn", "passed": True},
        "slide_count": {
            "advisory": True,
            "status": "warn",
            "passed": False,
            "expected": 10,
            "actual": 8,
        },
        "_eval_report": {"token": "x"},
    }
    assert [
        check_status(checks[k])
        for k in ("A", "C", "G", "numeric_grounding", "review_verdict", "lexicon_check")
    ] == ["fail", "ok", "not_measured", "fail", "warn", "warn"]
    assert check_status("x") is None
    found = check_findings(
        checks, titles={"lexicon_check": "사전에 없는 낱말"}, skip={"checker_crosscheck"},
        locale="ko",
    )
    assert [f["code"] for f in found] == [
        "A",
        "numeric_grounding",
        "review_verdict",
        "lexicon_check",
        "slide_count",
    ]
    a, num, review, lex, slides = found
    assert a["gate"] == "A" and a["title"] == "요청한 내용에 제대로 답했는지" and a["help"]
    assert num["title"] == "근거 자료로 확인되지 않는 숫자" and num["examples"] == ["115%"]
    assert review["note"] == "표를 고칠 것" and review["title"] == "review_verdict"
    assert lex["title"] == "사전에 없는 낱말" and lex["examples"] == ["발포"]
    assert (slides["expected"], slides["actual"]) == (10, 8)
    assert check_texts("en")["title"]["D"].startswith("The response took longer")


def test_output_checks_are_kept_in_the_stored_shape(tmp_path):
    from agent_evaluator.output_signals import as_checks

    evidence = "목표 12억 원 대비 실적 13.2억 원. 차이 1.2억 원, 달성률 110%."
    m = PerformanceMonitor(
        output_dir=str(tmp_path),
        output_checks=True,
        pre_record=[lambda t, o: o.update(context=evidence)],
    )

    @_deco(m, task_type="qa", question_arg="question")
    def run(question):
        return "달성률 115% — 목표 대비 1.8억 원 초과 달성했다."

    run("달성률을 계산해줘")
    checks = as_checks(m.tasks[-1].extra["output_signals"])
    assert (
        checks["numeric_grounding"]["passed"] is False
        and checks["numeric_grounding"]["checked"] >= 1
    )
    assert {"score", "status", "passed", "not_measured", "unsupported"} <= set(
        checks["numeric_grounding"]
    )
    assert as_checks(None) == {} and as_checks({}) == {}


def test_consecutive_failures_use_the_newest_rules():
    from agent_evaluator.scorecard import EvalRecord, consecutive_failures

    def rec(day, passed, version="1.2+output_checks"):
        return EvalRecord(
            f"r{day}",
            {"A": {"score": 0.9 if passed else 0.3, "passed": passed}},
            scoring_version=version,
            at=f"2026-12-0{day}",
        )

    assert (
        consecutive_failures([rec(1, True), rec(2, False), rec(3, False), rec(4, False, "1.2")])
        == 2
    )
    assert consecutive_failures([rec(1, False), rec(2, True)]) == 0
    assert consecutive_failures([]) == 0


# ---------- v1.3.4: a verified failure is not complete ----------


def test_verified_failure_lowers_tcr_and_gate_c(tmp_path):
    def run_one(output):
        m = PerformanceMonitor(
            output_dir=str(tmp_path / str(len(output))),
            output_checks=True,
            gate_c_include_sla=False,
        )

        @_deco(m, task_type="qa", question_arg="question")
        def run(question):
            return output

        run("3분기 출장비 총액과 건수를 알려줘")
        report = m.generate_report()
        return (
            m.tasks[-1],
            report.extra_metrics["harness_groups"]["C"]["score"],
            report.accuracy_metrics["tcr"]["tcr"],
        )

    task, c, tcr = run_one(
        "회의록 작성 요령: 목적과 참석자, 결정 사항을 정리하고 다음 할 일을 적습니다."
    )
    assert task.extra["output_signals"]["failure"] == "off_topic" and task.completion_score == 0.0
    assert c == 0.0 and tcr == 0.0
    good_task, good_c, good_tcr = run_one(ANSWER)
    assert good_task.completion_score == 1.0 and good_c == 1.0 and good_tcr == 100.0


def test_everyday_period_words_are_not_broken_terms():
    from agent_evaluator.grounding import term_suspects

    evidence = (
        "전분기 대비 매출이 늘었다. "
        * 4
        + "3분기 영업이익은 전분기 대비 12% 늘었고 인건비는 줄었다. "
        "발표 노트는 회의 전에 공유한다. 1분기 착수 보고는 팀장이 한다."
    )
    good = "3분기가 끝나 분기 종료 보고를 한다. 영업이익은 전기 대비 12% 늘었다."
    assert term_suspects(good, evidence) == []
    bad = "1분 착수 보고는 팀장이 한다. 발포 노트는 회의 전에 공유한다."  # real slips are still caught
    assert {s["found"] for s in term_suspects(bad, evidence)} == {"1분", "발포"}


def test_legal_terms_are_not_confused_as_typos():
    """법리/법률(2026-12-26, HAIR-Platform 계약서 검토 파이프라인 실측) — 같은 길이·같은 첫소리(ㄹ)라
    `_one_syllable_off()`가 typo로 보지만, "반사/발사"처럼 둘은 전혀 다른 뜻의 정상 낱말이다
    (법리=법 해석·논리, 법률=법령 그 자체)."""
    from agent_evaluator.grounding import term_suspects

    evidence = (
        "본 계약은 상법 제105조에 따른 상인 간 거래로서 법률 적용 여부를 검토해야 한다. "
        "법률 해석상 지연손해금의 상한은 법정 최고율을 넘을 수 없다. " * 3
        + "계약 당사자는 법률에 따른 권리와 의무를 진다."
    )
    good = "법정 최고율 적용 법리는 상인 간 거래인지에 따라 달라진다."
    assert term_suspects(good, evidence) == []
