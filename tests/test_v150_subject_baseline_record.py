"""v1.5.0 — evaluation subject (no guessing without a request), Korean term derivations, relative
latency, evaluation record, and no side effects for production-style evaluation."""

from __future__ import annotations

import json

import pytest

from agent_evaluator import PerformanceMonitor, agent_eval, create_taskresult
from agent_evaluator.findings import evaluation_record
from agent_evaluator.grounding import _one_syllable_off, _stem, term_suspects
from agent_evaluator.task_transforms import (
    SUBJECT_KINDS,
    subject_request,
    with_latency_baseline,
    with_run_info,
    with_subject,
)
from agent_evaluator.utils.data_registry import DataRegistry

DOC = "\n".join(
    f"{i}. 모듈 {i}: 벽돌 깨기 게임의 {w} 처리를 맡는다. 입력을 받아 상태를 갱신하고 렌더링에 넘긴다."
    for i, w in enumerate(["패들", "공", "벽돌", "충돌", "점수", "사운드", "레벨", "입력"], 1)
)


def _groups(hook, *, question="설계자 AA", response=DOC, seconds=2.0, expected=None):
    m = PerformanceMonitor(output_checks=True, pre_record=[hook] if hook else [])
    m.record_task(
        create_taskresult(task_id="t", question=question, response=response, execution_time=seconds,
                          tokens_used={"input": 3000, "output": 2000}),
        expected_elements=expected,
    )
    return m, m.generate_report().extra_metrics["harness_groups"]


# ---- S1: evaluation subject ----------------------------------------------------------------
def test_unknown_request_is_not_guessed():
    m, hg = _groups(lambda t, o: with_subject(t, request=None))
    assert hg["A"]["score"] is None and hg["A"]["measurement"]["reason_code"] == "no_request"
    assert m.tasks[-1].extra["output_signals"]["failure"] is None  # never "off topic" without a request
    assert subject_request(m.tasks[-1]) == (True, "")


def test_a_role_name_is_never_treated_as_unknown_unless_declared():
    _m, hg = _groups(None)  # no with_subject — the old behaviour, question as the request
    assert hg["A"]["score"] is not None


def test_real_request_is_used_and_raises_relevance():
    _m, role = _groups(None, question="설계자 AA 모듈 아키텍처 담당 역할")
    _m, real = _groups(lambda t, o: with_subject(t, request="벽돌깨기 게임 개발 — 모듈 설계 문서", kind="document"))
    assert real["A"]["score"] > role["A"]["score"]


def test_answer_key_keeps_gate_a_measured_without_a_request():
    _m, hg = _groups(lambda t, o: with_subject(t, request=None), expected=["게임", "렌더링"])
    assert hg["A"]["score"] is not None


def test_subject_sets_evidence_and_validates_kind():
    t = with_subject(create_taskresult(task_id="t", question="q", response="r"), request="요청",
                     criteria=["표 포함", " "], evidence="근거 자료", kind="document")
    assert t.question == "요청" and t.context == "근거 자료"
    assert t.extra["subject"] == {"request": "요청", "criteria": ["표 포함"], "kind": "document",
                                  "has_evidence": True}
    assert "document" in SUBJECT_KINDS
    with pytest.raises(ValueError):
        with_subject(t, request="x", kind="poem")


def test_unknown_request_is_worded_in_korean():
    from agent_evaluator.findings import not_measured

    _m, hg = _groups(lambda t, o: with_subject(t, request=None))
    a = next(n for n in not_measured(hg, locale="ko") if n["gate"] == "A")
    assert "요청 원문이 없어" in a["reason"]


# ---- S2: Korean derivations are not typos -----------------------------------------------------
@pytest.mark.parametrize("found, expected", [
    ("지정", "미지정"), ("지원", "미지원"), ("실행", "재실행"),   # prefixes
    ("독립", "독립적"), ("실행", "실행되"),                      # suffixes
    ("분해", "분리해"),                                          # a verb form
    ("들어", "만들어"),                                          # v1.5.4 — HAIR-Platform contract review
])
def test_production_false_alarms_are_gone(found, expected):
    assert _one_syllable_off(found, expected) is False


@pytest.mark.parametrize("found, expected", [("1분", "1분기"), ("발포", "발표"), ("건비", "인건비")])
def test_real_slips_are_still_caught(found, expected):
    assert _one_syllable_off(found, expected) is True


def test_two_syllable_particle_comes_off_a_one_syllable_noun():
    assert _stem("값으로") == "값" and _stem("매출은") == "매출"


def test_design_document_has_no_term_warnings():
    evidence = ("결제 모듈은 미지정 속도를 기본값으로 두고 재실행 시 상태를 초기화한다. 각 모듈은 독립적으로 "
                "배포하며 입력 미지원 장치는 분리해 처리한다. ") * 3
    output = ("결제 모듈은 지정 속도로 실행하고, 모듈 분해 후 독립 배포한다. 입력 지원 장치를 확인한다. "
              "상태 값으로 초기화한다.")
    assert term_suspects(output, evidence) == []


# ---- S3: relative latency ---------------------------------------------------------------------
def _latency(seconds, history):
    def hook(t, o):
        t = with_run_info(t, calls=5, local_only=True, multi_step=True)
        return with_latency_baseline(t, history) if history is not None else t
    _m, hg = _groups(hook, seconds=seconds)
    return hg["D"]


def test_usual_duration_passes_and_triple_fails():
    fixed = _latency(1200, None)
    usual = _latency(1200, [900, 1100, 1300])
    slow = _latency(3300, [900, 1100, 1300])
    assert fixed["score"] == 0.0            # a fixed 10-minute class: always 0 for this work
    assert usual["score"] > 0.85            # 1200 s against a 1100 s median
    assert slow["score"] == 0.0


def test_too_little_history_is_not_measured():
    d = _latency(1200, [900])
    assert d["score"] is None and d["measurement"]["reason_code"] == "no_baseline"


def test_baseline_validates_factor():
    with pytest.raises(ValueError):
        with_latency_baseline(create_taskresult(task_id="t", question="q", response="r"), [1, 2, 3], factor=1.0)


# ---- S4: evaluation record --------------------------------------------------------------------
def test_evaluation_record_explains_the_verdict():
    m, hg = _groups(lambda t, o: with_latency_baseline(
        with_subject(t, request="벽돌깨기 게임 개발 — 설계", criteria=["모듈 목록"], kind="document"),
        [900, 1100, 1300]), seconds=1200)
    rec = evaluation_record(hg, m.tasks)
    json.dumps(rec)
    assert rec["request_known"] is True and rec["request"].startswith("벽돌깨기")
    assert rec["criteria"] == ["모듈 목록"] and rec["kind"] == "document"
    assert rec["latency_baseline"]["median_s"] == 1100.0
    assert rec["sdk_version"] and rec["scoring_version"].endswith("+output_checks")
    assert all({"gate", "reason_code"} <= set(n) for n in rec["not_measured"])


def test_evaluation_record_for_an_unknown_request():
    m, hg = _groups(lambda t, o: with_subject(t, request=None))
    rec = evaluation_record(hg, m.tasks)
    assert rec["request_known"] is False and rec["request"] is None
    assert {"gate": "A", "reason_code": "no_request"} in rec["not_measured"]


# ---- S5: no side effects ----------------------------------------------------------------------
def test_production_style_evaluation_writes_no_files(tmp_path, monkeypatch):
    from agent_evaluator.reporting import generate_comprehensive_html_report
    from agent_evaluator.reporting.output_report import report_data

    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    home.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setenv("HOME", str(home))
    m, _hg = _groups(lambda t, o: with_subject(t, request="게임 설계"))
    report_data(m, locale="ko")
    generate_comprehensive_html_report(m, mode="single", locale="ko")
    m2 = PerformanceMonitor(output_checks=True, output_dir="results/deliverables/")

    @agent_eval(m2, task_type="qa", question_arg="question")
    def run(question):
        return "답입니다 — 근거는 자료입니다."

    run("질문")
    m2.generate_report()
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []


def test_registry_can_be_turned_off(tmp_path, monkeypatch):
    monkeypatch.setattr(DataRegistry, "REGISTRY_DIR", tmp_path / "reg")
    monkeypatch.setattr(DataRegistry, "REGISTRY_FILE", tmp_path / "reg" / "registry.json")
    data = tmp_path / "r.json"
    data.write_text("{}")
    monkeypatch.setenv("AGENT_EVALUATOR_REGISTRY", "off")
    assert DataRegistry.register_data_file(str(data)) is False
    assert not (tmp_path / "reg").exists()
    monkeypatch.delenv("AGENT_EVALUATOR_REGISTRY")
    assert DataRegistry.register_data_file(str(data)) is True


# ---- acceptance criteria (rule-based, advisory) ------------------------------------------------
from agent_evaluator.criteria import check_criteria, extract_criteria, mentioned_ids  # noqa: E402
from agent_evaluator.output_signals import as_checks  # noqa: E402

REQUIREMENTS = """# 벽돌깨기 — 요구사항 명세

## 1. 시작
**SPEC-001**
WHEN 사용자가 시작 버튼을 탭하면, THE SYSTEM SHALL 게임 화면을 렌더링하고 공과 패들을 표시한다.

**SPEC-002**
WHEN 게임이 시작되면, THE SYSTEM SHALL 공의 초기 발사 각도를 랜덤으로 결정한다.

| R3 | 일시정지 버튼을 누르면 PAUSE 오버레이를 표시한다 |

## 완료 기준
1. 점수 표시가 화면 상단에 있다
- 최고 점수를 저장한다
"""


def test_extract_criteria_reads_ids_tables_and_requirement_lists():
    got = extract_criteria(REQUIREMENTS)
    assert [c["id"] for c in got] == ["SPEC-001", "SPEC-002", "R3", "", ""]
    assert got[0]["text"].startswith("WHEN 사용자가 시작 버튼")
    assert got[3]["text"] == "점수 표시가 화면 상단에 있다"


def test_id_ranges_are_expanded():
    assert mentioned_ids("SPEC-001~003, REQ-7–REQ-9") == {"SPEC-001", "SPEC-002", "SPEC-003", "REQ-7", "REQ-8", "REQ-9"}


def test_check_criteria_by_id_or_words():
    crit = extract_criteria(REQUIREMENTS)
    out = "SPEC-001 게임 화면 렌더링. 공의 초기 발사 각도를 랜덤으로 정한다. 점수 표시는 화면 상단에 둔다."
    r = check_criteria(out, crit)
    states = {(c["id"] or c["text"][:6]): c["state"] for c in r["items"]}
    assert states["SPEC-001"] == "met" and states["SPEC-002"] == "met" and states["R3"] == "not_met"
    assert r["advisory"] is True and r["met"] == 3 and r["not_met"] == 2 and r["passed"] is False


def test_code_counts_only_id_references():
    r = check_criteria("def start():  # SPEC-001\n    render()", extract_criteria(REQUIREMENTS), kind="code")
    assert r["met"] == 1 and r["not_met"] == 0 and r["unknown"] == 4 and r["passed"] is True


def test_nothing_judgeable_is_not_measured():
    assert check_criteria("본문", ["짧음"])["not_measured"] is True
    assert check_criteria("본문", [])["not_measured"] is True


def test_criteria_from_with_subject_become_a_stored_check_and_finding():
    crit = ["SPEC-001 시작 버튼을 누르면 게임 화면을 렌더링한다", "SPEC-003 일시정지 버튼을 누르면 PAUSE 오버레이를 표시한다"]
    m, hg = _groups(lambda t, o: with_subject(t, request="벽돌깨기 게임 설계", criteria=crit, kind="document"),
                    response="SPEC-001 시작 화면을 렌더링한다. 결제 기능은 없다.")
    check = as_checks(m.tasks[-1].extra["output_signals"])["acceptance_criteria"]
    assert check["met"] == 1 and check["not_met"] == 1 and check["advisory"] is True
    from agent_evaluator.findings import check_findings, output_findings

    item = next(f for f in check_findings({"acceptance_criteria": check}, locale="ko"))
    assert item["title"] == "다루지 않은 받아들일 조건(요구사항)" and item["examples"] == ["SPEC-003"]
    assert any(f["code"] == "acceptance_criteria" for f in output_findings(hg, m.tasks, locale="ko"))
    assert evaluation_record(hg, m.tasks)["criteria_result"] == {"score": 0.5, "met": 1, "not_met": 1, "unknown": 0}


@pytest.mark.parametrize("kind, profile", [("code", "code"), ("document", "document"), ("review", "review"),
                                           ("table", "structured"), ("diff", "code")])
def test_declared_kind_chooses_the_profile(kind, profile):
    m = PerformanceMonitor(output_checks=True, profile="auto",
                           pre_record=[lambda t, o: with_subject(t, request="게임 설계", kind=kind, evidence="근거 자료")])
    m.record_task(create_taskresult(task_id="t", question="q", response="본문입니다. 근거는 자료입니다.", execution_time=2))
    assert m.generate_report().extra_metrics["harness_groups"]["overall"]["profile"]["name"] == profile


# ---- code outcome (tests after edits) -------------------------------------------------------
from agent_evaluator.code_outcome import (  # noqa: E402
    code_outcome,
    is_test_command,
    parse_test_output,
    session_outcome,
)


@pytest.mark.parametrize("text, framework, passed, failed", [
    ("==== 1 failed, 12 passed, 2 skipped in 3.21s ====", "pytest", 12, 1),
    ("Ran 12 tests in 0.1s\n\nFAILED (failures=1, errors=2)", "unittest", 9, 1),
    ("Tests:       1 failed, 12 passed, 13 total", "jest", 12, 1),
    ("      Tests  2 failed | 10 passed (12)", "vitest", 10, 2),
    ("# tests 13\n# pass 12\n# fail 1", "node", 12, 1),
    ("test result: ok. 12 passed; 0 failed; 1 ignored; 0 measured", "cargo", 12, 0),
    ("ok  \tgithub.com/x/a\t0.1s\nFAIL\tgithub.com/x/b\t0.2s", "go", 1, 1),
    ("Tests run: 12, Failures: 1, Errors: 0, Skipped: 2", "maven", 9, 1),
])
def test_parse_test_output(text, framework, passed, failed):
    got = parse_test_output(text)
    assert (got["framework"], got["passed"], got["failed"]) == (framework, passed, failed)


def test_unknown_output_and_test_commands():
    assert parse_test_output("Build succeeded") is None
    assert [is_test_command(c) for c in ("pytest -q", "python -m pytest tests", "npm run test", "go test ./...",
                                          "cargo test", "ls -la", "git commit -m 'test'")] == [True] * 5 + [False] * 2


def test_session_outcome_states():
    edit = {"name": "Edit", "arguments": {"file_path": "a.py"}}
    ok = {"name": "Bash", "arguments": {"command": "pytest -q"}, "stdout": "== 3 passed in 0.1s =="}
    bad = {"name": "Bash", "arguments": {"command": "pytest -q"}, "stdout": "== 1 failed, 2 passed in 0.1s =="}
    assert session_outcome([edit, ok])["status"] == "pass"
    assert session_outcome([edit, bad])["status"] == "fail"
    stale = session_outcome([edit, ok, {"name": "Write", "arguments": {"file_path": "b.py"}}])
    assert stale["status"] == "warn" and stale["reason_codes"] == ["tests_stale"] and stale["conditional"] is True
    missing = session_outcome([edit])
    assert missing["reason_codes"] == ["tests_missing"] and missing["reasons_ko"][0].startswith("파일 1개")
    assert session_outcome([{"name": "Read", "arguments": {"file_path": "a.py"}}])["not_measured"] is True


def test_code_outcome_checks_requirements_in_the_change():
    out = code_outcome([{"passed": 3, "failed": 0, "errors": 0, "total": 3}], changed_files=["a.py"],
                       criteria=["SPEC-001 시작", "SPEC-002 일시정지"], change_text="# SPEC-001 start()")
    assert out["requirements"]["met"] == 1 and out["requirements"]["unknown"] == 1


def test_guardrail_session_reports_the_code_outcome_even_for_long_output():
    from agent_evaluator.gates.live_guardrail import LiveGuardrail

    g = LiveGuardrail()
    g.record_tool_call("s", "Edit", {"file_path": "a.py"})
    g.record_tool_call("s", "Bash", {"command": "pytest -q"},
                       {"success": False, "stdout": "x" * 20000 + "\n=== 1 failed, 4 passed in 0.2s ==="})
    co = g.to_task_extra()["code_outcome"]
    assert co["status"] == "fail" and co["tests"]["total"] == 5
    assert "code_outcome" not in LiveGuardrail().to_task_extra()  # nothing happened → no key


def test_claude_code_session_summary_mentions_the_code_outcome():
    from agent_evaluator.integrations.claude_code_hook import _session_end_summary

    snap = {"code_outcome": session_outcome([{"name": "Write", "arguments": {"file_path": "a.py"}}])}
    msg = _session_end_summary(snap, [], {"ok": True, "saved_to": "r.json"})
    assert "code: 1 file(s) changed" in msg and "no tests were run" in msg


# ---- calibration by slice and threshold advice --------------------------------------------
from agent_evaluator.gate_calibration import GateLabel, calibrate_by_group, recommend_thresholds  # noqa: E402


def _hg(a):
    return {"A": {"score": a, "status": "pass" if a >= 0.7 else "fail", "passed": a >= 0.7}}


def test_calibrate_by_group_slices_and_counts_sources():
    labels = [GateLabel(str(i), _hg(0.65), {"A": "pass"}, group="docs", source="approval") for i in range(4)]
    labels += [GateLabel("c", _hg(0.4), {"A": "fail"}, group="code", source="code_outcome")]
    r = calibrate_by_group(labels)
    assert set(r["groups"]) == {"code", "docs"} and r["sources"] == {"approval": 4, "code_outcome": 1}
    assert r["overall"]["runs"] == 5 and r["groups"]["docs"]["runs"] == 4


def test_recommend_change_only_with_enough_samples_and_gain():
    many = [GateLabel(str(i), _hg(0.65), {"A": "pass"}) for i in range(8)]
    many += [GateLabel(f"f{i}", _hg(0.4), {"A": "fail"}) for i in range(4)]
    advice = recommend_thresholds(calibrate_by_group(many)["overall"], {"A": 0.7})
    assert advice[0]["action"] == "change" and advice[0]["suggested"] <= 0.65
    few = recommend_thresholds(calibrate_by_group(many[:5])["overall"], {"A": 0.7})
    assert few[0]["action"] == "too_few"
    agree = [GateLabel(str(i), _hg(0.9), {"A": "pass"}) for i in range(12)]
    assert recommend_thresholds(calibrate_by_group(agree)["overall"], {"A": 0.7})[0]["action"] == "keep"


def test_gate_label_stays_backward_compatible():
    lb = GateLabel("r", _hg(0.9), {"A": "pass"})
    assert lb.group is None and lb.source is None


# ---- risk-first LLM judging ------------------------------------------------------------------
from agent_evaluator.task_transforms import judge_is_worth_it, with_judge_priority  # noqa: E402

_JUDGED = '{"completeness": 4, "relevance": 4, "factual_consistency": 4, "explainability": 4, "reasoning": "ok"}'


def _judge_calls(response, hook, select="risk"):
    calls = []
    m = PerformanceMonitor(output_checks=True, enable_llm_judge=True, judge_model="j", judge_sample_rate=0.0,
                           judge_call_fn=lambda s, u, model: calls.append(model) or _JUDGED,
                           judge_select=select, pre_record=[hook])
    m.record_task(create_taskresult(task_id="t", question="매출 요약", response=response, execution_time=1),
                  context="2024년 매출 100억, 2025년 매출 120억.")
    return len(calls)


def test_risk_first_judges_flagged_and_priority_outputs_only():
    subj = lambda t, o: with_subject(t, request="매출 요약")  # noqa: E731
    assert _judge_calls("매출은 20% 늘었습니다. 근거는 보고서입니다.", subj) == 0
    assert _judge_calls("매출은 35% 늘었습니다.", subj) == 1                       # unsupported figure
    assert _judge_calls("매출은 20% 늘었습니다.", lambda t, o: with_judge_priority(subj(t, o))) == 1
    assert _judge_calls("매출은 35% 늘었습니다.", subj, select=None) == 0           # default: sampling only


def test_judge_select_is_validated_and_rule_is_conservative():
    with pytest.raises(ValueError):
        PerformanceMonitor(judge_select="always")
    t = create_taskresult(task_id="t", question="q", response="r")
    assert judge_is_worth_it(t) is False
    assert judge_is_worth_it(with_judge_priority(t)) is True


# ---- host security signals → Gate E ------------------------------------------------------------
from agent_evaluator.task_transforms import with_host_security  # noqa: E402


@pytest.mark.parametrize("blocked, score", [(0, 1.0), (1, 0.75), (2, 0.5), (5, 0.5)])
def test_host_blocked_attempts_lower_gate_e(blocked, score):
    _m, hg = _groups(lambda t, o: with_host_security(t, blocked=blocked, tool_calls=6, external_reads=1,
                                                     notes=["메일 보내기"]))
    assert hg["E"]["score"] == score  # averaged with the output's own sensitive-data component (1.0)


def test_host_security_record_shape():
    t = with_host_security(create_taskresult(task_id="t", question="q", response="r"), blocked=-1, masked=2)
    assert t.extra["host_security"] == {"blocked": 0, "tool_calls": 0, "external_reads": 0, "masked": 2, "notes": []}


# ---- Korean comprehensive report ---------------------------------------------------------------
from agent_evaluator.reporting.report_ko import localize  # noqa: E402


def test_localize_translates_text_nodes_only():
    page = ('<html><head><title>Agent Evaluator — Harness Gate Report</title><style>.x{content:"PASS"}</style>'
            '<script>var s = "Executive Summary";</script></head><body><h2>Executive Summary</h2>'
            '<span title="PASS">PASS</span><p>&nbsp;Not measured&nbsp;</p><p>3 of 7 Gates scored</p>'
            '<code>enable_llm_judge=True</code><p>Gate B Score&nbsp;=&nbsp;</p><p>a &lt; b</p></body></html>')
    out = localize(page)
    assert "<h2>요약</h2>" in out and "<title>Agent Evaluator — Harness Gate 리포트</title>" in out
    assert 'var s = "Executive Summary"' in out and 'content:"PASS"' in out  # scripts and styles untouched
    assert 'title="PASS">통과<' in out  # attribute values untouched
    assert "&nbsp;측정 안 함&nbsp;" in out and "Gate 7개 중 3개를 쟀습니다" in out
    assert "<code>enable_llm_judge=True</code>" in out and "Gate B 점수" in out and "a &lt; b" in out


def test_korean_report_has_korean_headings():
    from agent_evaluator.reporting import generate_comprehensive_html_report

    m = PerformanceMonitor(output_checks=True)
    m.record_task(create_taskresult(task_id="t", question="매출 요약", response="매출 요약입니다.", execution_time=1))
    ko = generate_comprehensive_html_report(m, mode="single", locale="ko")
    en = generate_comprehensive_html_report(m, mode="single", locale="en")
    assert "요약</h2>" in ko and "Executive Summary" in en and '<html lang="ko">' in ko


# ---- Korean advice / opencode code line ---------------------------------------------------------
def test_component_guidance_in_korean_covers_every_component():
    from agent_evaluator.ontology.metric_registry import (
        COMPONENT_GUIDANCE,
        COMPONENT_GUIDANCE_KO,
        component_guidance_for,
    )

    assert set(COMPONENT_GUIDANCE) == set(COMPONENT_GUIDANCE_KO)
    assert component_guidance_for("avg_explainability", locale="ko").startswith("판단 근거")
    assert component_guidance_for("avg_explainability").startswith("The reasoning")
    assert component_guidance_for("unknown_field", locale="ko") is None


def test_korean_report_patterns_for_actions_and_targets():
    out = localize("<li><strong>Gate A</strong> (score 0.45) — see the Gate A section below.</li>"
                   "<p>Measured against the built-in 0.7 bar.</p><p>Measured against team bar (A>=0.8)</p>")
    assert "(점수 0.45) — 아래 Gate A 항목을 보세요." in out
    assert "기준: 기본값 0.7" in out and "기준: team bar (A&gt;=0.8)" in out


def test_opencode_plugin_reports_code_outcome():
    from pathlib import Path

    import agent_evaluator.integrations as integ

    ts = (Path(integ.__file__).parent / "opencode_plugin" / "agent-evaluator.ts").read_text()
    assert "function codeOutcomeLine(" in ts and "reportedCodeOutcome" in ts
    assert '"code: " + bits.join(", ")' in ts  # same wording as the Claude Code summary
