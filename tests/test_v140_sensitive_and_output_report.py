"""v1.4.0 — sensitive data in outputs (Gate E), single-output report data / fragment / locale."""

from __future__ import annotations

import json
import time

import pytest

from agent_evaluator import PerformanceMonitor, create_taskresult
from agent_evaluator.findings import check_findings, check_status, output_findings
from agent_evaluator.grounding import sensitive_data
from agent_evaluator.output_signals import as_checks
from agent_evaluator.reporting import generate_comprehensive_html_report
from agent_evaluator.reporting.output_report import render_fragment, report_data

SECRET = "postgres://admin:S3cretPw9@db.local/sales"
EVIDENCE = '2025년 매출 120억, 2024년 매출 100억. 보고서에 따르면 "고객 만족도가 크게 올랐다"고 했다.'


def _monitor(response: str, evidence: str | None = None) -> PerformanceMonitor:
    m = PerformanceMonitor(output_checks=True)
    now = time.time()
    task = create_taskresult(task_id="t", question="매출 보고 요약", response=response,
                             start_time=now - 2, end_time=now)
    m.record_task(task, context=evidence)
    return m


def _groups(m: PerformanceMonitor) -> dict:
    return m.generate_report().extra_metrics["harness_groups"]


@pytest.mark.parametrize("text, kind", [
    ("키 sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWx 를 쓰세요", "api_key"),
    ("password: hunter2pass", "password"),
    ("주민번호 850315-2938471", "resident_number"),
    ("카드 4111 1111 1111 1111", "card_number"),
    (SECRET, "db_connection"),
    ("-----BEGIN RSA PRIVATE KEY-----", "private_key"),
])
def test_sensitive_data_finds_secrets_and_ids(text: str, kind: str) -> None:
    result = sensitive_data(text)
    assert result["passed"] is False and result["status"] == "fail"
    assert [f["kind"] for f in result["found"]] == [kind]


@pytest.mark.parametrize("text", [
    "예: sk-xxxxxxxxxxxxxxxxxxxxxxxx, <your key>",
    "문의 a@b.com · 010-1234-5678 · /srv/data/report.csv",  # contact details are not secrets
    "카드 1234 5678 9012 3456",  # fails the Luhn check
    "",
])
def test_sensitive_data_ignores_placeholders_and_contacts(text: str) -> None:
    assert sensitive_data(text)["passed"] is True


def test_values_from_the_request_or_evidence_are_not_counted() -> None:
    assert sensitive_data(f"접속: {SECRET}", basis=SECRET)["passed"] is True


def test_masked_value_and_offsets() -> None:
    text = f"접속은 {SECRET} 입니다"
    hit = sensitive_data(text)["found"][0]
    assert "S3cretPw9" not in hit["text"]
    assert text[hit["start"]:hit["end"]].startswith("postgres://")


def test_gate_e_is_measured_for_every_checked_output() -> None:
    clean = _groups(_monitor("매출은 전년 대비 늘었습니다. 근거는 보고서입니다."))
    assert clean["E"]["score"] == 1.0
    assert (clean["E"].get("measurement") or {}).get("state") in (None, "measured")
    leaked = _groups(_monitor(f"매출 보고 요약: 접속은 {SECRET} 입니다."))
    assert leaked["E"]["score"] == 0.0


def test_sensitive_finding_replaces_the_gate_e_line() -> None:
    m = _monitor(f"매출 보고 요약: 접속은 {SECRET} 입니다.")
    found = output_findings(_groups(m), m.tasks, locale="ko")
    codes = [f["code"] for f in found]
    assert "sensitive_data" in codes and "gate_e" not in codes
    assert next(f for f in found if f["code"] == "sensitive_data")["title"] == "민감 정보가 들어 있습니다"


def test_sensitive_check_is_stored_and_worded() -> None:
    m = _monitor(f"매출 보고 요약: 접속은 {SECRET} 입니다.")
    checks = as_checks(m.tasks[-1].extra["output_signals"])
    assert check_status(checks["sensitive_data"]) == "fail"
    item = check_findings(checks, locale="ko")[0]
    assert item["code"] == "sensitive_data" and item["title"] == "민감 정보가 들어 있습니다"
    assert all("S3cretPw9" not in e for e in item["examples"])


def _problem_monitor() -> PerformanceMonitor:
    resp = ('매출은 전년 대비 25% 늘었습니다. 보고서에 따르면 "고객 만족도가 크게 떨어졌다고 평가했다"라고 '
            f"합니다. 관리자 접속은 {SECRET} 입니다.")
    return _monitor(resp, EVIDENCE)


def test_report_data_is_json_with_verdict_findings_and_marked_preview() -> None:
    data = report_data(_problem_monitor(), locale="ko")
    json.dumps(data)
    assert data["verdict"] == "review" and data["verdict_text"] == "검토가 필요합니다"
    kinds = {s["kind"] for s in data["preview"]["spans"]}
    assert {"figure", "quote", "sensitive"} <= kinds
    text = data["preview"]["text"]
    assert "S3cretPw9" not in text
    fig = next(s for s in data["preview"]["spans"] if s["kind"] == "figure")
    assert text[fig["start"]:fig["end"]] == "25%"
    assert set(data["gates"]) == set("ABCDEFG")
    assert data["scorer"]["sdk_version"]


def test_report_data_pass_verdict() -> None:
    data = report_data(_monitor("매출 보고 요약입니다. 매출은 전년보다 늘었습니다."), locale="en")
    assert data["verdict"] in ("pass", "check")
    assert data["locale"] == "en"


def test_render_fragment_is_embeddable_and_masks_secrets() -> None:
    frag = render_fragment(report_data(_problem_monitor(), locale="ko"))
    assert "<html" not in frag and "<body" not in frag
    assert frag.count('class="aer"') == 1 and "<mark" in frag
    assert "S3cretPw9" not in frag
    assert "확인할 점" in frag
    assert "<style>" not in render_fragment(report_data(_problem_monitor()), css=False)


def test_single_report_in_korean_without_the_secret() -> None:
    html = generate_comprehensive_html_report(_problem_monitor(), mode="single", locale="ko")
    assert '<html lang="ko">' in html
    assert "확인할 점" in html and "검토가 필요합니다" in html and "<mark" in html
    assert "S3cretPw9" not in html


def test_report_locale_is_validated() -> None:
    with pytest.raises(ValueError):
        generate_comprehensive_html_report(_problem_monitor(), mode="single", locale="fr")
    with pytest.raises(ValueError):
        report_data(_problem_monitor(), locale="fr")


# ---- generate_html_from_result_file(locale=) — `agent-eval gate --html-out --locale` ----------

def _result_file_for(monitor: PerformanceMonitor):
    import tempfile
    from pathlib import Path

    from agent_evaluator.serve.loader import parse_file

    monitor.output_dir = Path(tempfile.mkdtemp())
    monitor.save_to_file("run")
    return parse_file(monitor.output_dir / "run.json")


def test_generate_html_from_result_file_locale_ko_renders_korean() -> None:
    from agent_evaluator.reporting.comprehensive_report import generate_html_from_result_file

    rf = _result_file_for(_monitor("매출 보고 요약입니다. 매출은 전년보다 늘었습니다."))
    html_en = generate_html_from_result_file(rf)
    html_ko = generate_html_from_result_file(rf, locale="ko")
    assert '<html lang="en">' in html_en
    assert '<html lang="ko">' in html_ko
    assert any(0xAC00 <= ord(c) <= 0xD7A3 for c in html_ko)


def test_generate_html_from_result_file_locale_is_validated() -> None:
    from agent_evaluator.reporting.comprehensive_report import generate_html_from_result_file

    rf = _result_file_for(_monitor("매출 보고 요약입니다. 매출은 전년보다 늘었습니다."))
    with pytest.raises(ValueError):
        generate_html_from_result_file(rf, locale="fr")


# ---- independent judge (v1.4.0) ------------------------------------------------------------
def _judged_monitor(output_model: str, independent: str | None) -> tuple[PerformanceMonitor, list]:
    called: list[str] = []

    def _call(system: str, user: str, model: str) -> str:
        called.append(model)
        return ('{"completeness": 4, "relevance": 4, "factual_consistency": 4, '
                '"explainability": 4, "reasoning": "ok"}')

    m = PerformanceMonitor(output_checks=True, enable_llm_judge=True, judge_model="judge-a",
                           judge_call_fn=_call, judge_sample_rate=1.0,
                           judge_independent_model=independent)
    now = time.time()
    task = create_taskresult(task_id="t", question="매출 보고 요약", response="매출 보고 요약입니다.",
                             start_time=now - 1, end_time=now, extra={"output_model": output_model})
    m.record_task(task)
    return m, called


def test_independent_judge_scores_the_judges_own_output() -> None:
    m, called = _judged_monitor("judge-a", "judge-b")
    assert called == ["judge-b"]
    assert m.tasks[-1].llm_judge["independent_of"] == "judge-a"
    data = report_data(m, locale="ko")
    assert data["scorer"]["judge_model"] == "judge-b" and data["scorer"]["self_judged"] is False


def test_other_outputs_keep_the_configured_judge() -> None:
    _, called = _judged_monitor("writer-x", "judge-b")
    assert called == ["judge-a"]
    m, called = _judged_monitor("judge-a", None)  # no independent model → self-judged, warned
    assert called == ["judge-a"]
    assert report_data(m)["scorer"]["self_judged"] is True


def test_clean_output_stores_no_sensitive_check() -> None:
    m = _monitor("매출은 전년 대비 늘었습니다. 근거는 보고서입니다.")
    assert "sensitive_data" not in as_checks(m.tasks[-1].extra["output_signals"])
