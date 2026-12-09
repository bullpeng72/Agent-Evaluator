"""
ch33_production_output_checks.py — 운영 중 결과물 한 건 점검 (v1.3 ~ v1.4)
================================================================================
평가 세트가 아니라 **운영 중에 나온 결과물 한 건**을 그 자리에서 점검하고, 사람이 볼
"확인할 점"과 한국어 리포트로 돌려주는 흐름. 실제 한국어 업무 플랫폼이 쓰는 방식 그대로다.

  섹션 1  output_checks=True     — 결과물로 볼 수 없는 답(빈 답·무관한 답·반복·작업 메모)은
                                   확인된 실패, HTML은 보이는 글로, 요청의 "N장"은 실제 장 수로
  섹션 2  근거 대조(grounding)    — 숫자·인용·용어를 근거 자료와 대조(LLM 없이 계산)
  섹션 3  민감 정보(Gate E)       — API 키·비밀번호·주민등록번호·카드 번호가 새면 Gate E 0
  섹션 4  확인할 점(findings)     — 화면·리포트·결재가 같은 규칙과 같은 문구로(locale="ko")
  섹션 5  한국어 리포트           — report_data(JSON)·render_fragment(끼워 넣기)·HTML 리포트
  섹션 6  독립 채점 모델          — 채점 모델이 자기 답을 채점하게 되면 다른 모델이 대신
  섹션 7  성적표·실행 판정        — scorecard(통과율·95% 구간·추세)·evaluate_run(문제가 시작된 단계)

외부 호출 없음 — LLM 채점은 가짜 judge_call_fn으로 보여 준다(API 키 불필요).

의존성:
    pip install "agent-evaluator>=1.4.0"

실행:
    python Evaluator_Examples/ch33_production_output_checks.py

결과:
    results/ch33_report_ko.html   — 결과물 한 건용 한국어 리포트(문제 구간 표시)
    results/ch33_fragment.html    — 다른 화면에 끼워 넣는 HTML 조각
    results/ch33_report_data.json — 리포트 데이터(정본)
"""

import json
import time
from pathlib import Path

from agent_evaluator import PerformanceMonitor, create_taskresult
from agent_evaluator.findings import check_findings, output_findings
from agent_evaluator.grounding import (
    figures_check,
    quote_grounding,
    sensitive_data,
    term_consistency,
)
from agent_evaluator.output_signals import as_checks
from agent_evaluator.pipeline_runs import StageResult, evaluate_run
from agent_evaluator.reporting import generate_comprehensive_html_report
from agent_evaluator.reporting.output_report import render_fragment, report_data
from agent_evaluator.scorecard import EvalRecord, scorecard

_PROJECT_ROOT = Path(__file__).parent.parent
_OUTPUT_DIR = _PROJECT_ROOT / "results"
_OUTPUT_DIR.mkdir(exist_ok=True)

EVIDENCE = (
    "2025년 매출은 120억 원, 2024년 매출은 100억 원이다. 1분기 착수 예정. "
    '고객 설문 보고서에 따르면 "고객 만족도가 전년보다 크게 올랐다"고 한다.'
)


def record(
    response: str,
    *,
    question: str = "2025년 매출 보고서를 요약해줘",
    evidence: str | None = EVIDENCE,
    **monitor_kw,
) -> PerformanceMonitor:
    """결과물 한 건을 점검하는 모니터 — 운영에서는 결과물마다 새로 만든다."""
    monitor = PerformanceMonitor(output_checks=True, output_dir=str(_OUTPUT_DIR), **monitor_kw)
    now = time.time()
    task = create_taskresult(
        task_id="out-1", question=question, response=response, start_time=now - 3, end_time=now
    )
    monitor.record_task(task, context=evidence)
    return monitor


def signals_of(monitor: PerformanceMonitor) -> dict:
    return (monitor.tasks[-1].extra or {}).get("output_signals") or {}


def groups(monitor: PerformanceMonitor) -> dict:
    return monitor.generate_report().extra_metrics["harness_groups"]


# ===========================================================================
# 섹션 1: output_checks=True — 결과물로 볼 수 없는 답은 확인된 실패
# ===========================================================================
print("\n=== 섹션 1: output_checks=True — 결과물로 볼 수 없는 답 ===")
cases = {
    "정상 답": "2025년 매출은 120억 원으로 2024년 100억 원보다 20% 늘었습니다. 근거는 매출 보고서입니다.",
    "빈 답": "",
    "무관한 답": "오늘 점심 메뉴는 김치찌개가 좋겠습니다.",
    "반복": "\n".join(
        ["2025년 매출은 전년보다 늘었고 고객도 늘었습니다."] * 24
    ),  # 20자 넘는 같은 줄이 대부분 = 생성 루프
}
for name, resp in cases.items():
    m = record(resp)
    signals = signals_of(m)
    hg = groups(m)
    print(
        f"  {name:6s} → failure={signals['failure'] or '-':14s} Gate A={hg['A']['score']:.2f}  "
        f"Gate C={hg['C']['score']:.2f}"
    )

deck = (
    "<main>"
    + "".join(f"<section><h2>{i}장</h2><p>매출 요약</p></section>" for i in range(1, 8))
    + "</main>"
)
m = record(deck, question="매출 보고를 10장 HTML 발표자료로 만들어줘")
fmt = signals_of(m)["format"]
print(
    f"  발표자료 → 요청 {fmt[0]['expected']}장 / 실제 {fmt[0]['actual']}장 (passed={fmt[0]['passed']}) — "
    "HTML은 보이는 글로 채점"
)

# ===========================================================================
# 섹션 2: 근거 대조 — 숫자·인용·용어 (LLM 없이)
# ===========================================================================
print("\n=== 섹션 2: 근거 대조(grounding) ===")
answer = (
    '매출은 전년 대비 25% 늘었습니다. 1분 착수 예정입니다. 보고서에 따르면 "고객 만족도가 전년보다 '
    '크게 떨어졌다"고 합니다.'
)
fig = figures_check(answer, EVIDENCE)
quo = quote_grounding(answer, EVIDENCE)
ter = term_consistency(answer, EVIDENCE)
print(
    f"  숫자  : 확인 {fig['checked']}개, 근거로 재현 안 됨 {[u['text'] for u in fig['unsupported']]}"
    "  (120억÷100억 → 20%라야 함)"
)
print(f"  인용  : 출처에 없는 인용 {[u['text'][:24] + '…' for u in quo['unsupported']]}")
print(
    f"  용어  : 근거와 한 음절 다른 낱말 {[(s['found'], s['expected']) for s in ter['suspects']]}"
)

# ===========================================================================
# 섹션 3: 민감 정보 — Gate E가 모든 결과물에서 측정된다 (v1.4.0)
# ===========================================================================
print("\n=== 섹션 3: 민감 정보(Gate E) ===")
leak = "매출 보고서 요약입니다. 접속 정보는 postgres://admin:S3cretPw9@db.local/sales 입니다."
print(f"  sensitive_data(): {sensitive_data(leak)['found']}   ← 값은 가려서 보고")
print(f"  예시 값은 세지 않음: {sensitive_data('예: sk-xxxxxxxxxxxxxxxxxxxxxxxx')['passed']}")
for name, resp in (("깨끗한 답", cases["정상 답"]), ("비밀값이 샌 답", leak)):
    print(f"  {name:8s} → Gate E = {groups(record(resp))['E']['score']}")

# ===========================================================================
# 섹션 4: 확인할 점 — 같은 규칙, 같은 문구
# ===========================================================================
print("\n=== 섹션 4: 확인할 점(findings, locale='ko') ===")
problem = answer + " 접속 정보는 postgres://admin:S3cretPw9@db.local/sales 입니다."
m = record(problem)
for f in output_findings(groups(m), m.tasks, locale="ko"):
    mark = "✗" if f["severity"] == "fail" else "⚠"
    print(f"  {mark} {f['title']}  (code={f['code']})")
print("  — 결과와 함께 저장하는 점검 dict(as_checks)에서 다시 뽑아도 같은 문구:")
for item in check_findings(as_checks(signals_of(m)), locale="ko"):
    print(f"    · {item['title']}  예: {item['examples']}")

# ===========================================================================
# 섹션 5: 한국어 리포트 — 데이터(JSON) · 끼워 넣기 조각 · HTML
# ===========================================================================
print("\n=== 섹션 5: 한국어 리포트 ===")
data = report_data(m, locale="ko")
print(f"  판정: {data['verdict']} — {data['verdict_text']}")
print(
    f"  미리보기 표시 구간: {[(s['kind'], data['preview']['text'][s['start'] : s['end']]) for s in data['preview']['spans']]}"
)
(_OUTPUT_DIR / "ch33_report_data.json").write_text(json.dumps(data, ensure_ascii=False, indent=2))
(_OUTPUT_DIR / "ch33_fragment.html").write_text(render_fragment(data))
html = generate_comprehensive_html_report(m, mode="single", locale="ko")
(_OUTPUT_DIR / "ch33_report_ko.html").write_text(html)
print(
    f"  HTML 리포트 {len(html.encode()) // 1024}KB — 비밀값 노출: {'S3cretPw9' in html} (가려서 표시)"
)

# ===========================================================================
# 섹션 6: 독립 채점 모델 — 자기 답 채점 피하기
# ===========================================================================
print("\n=== 섹션 6: 독립 채점 모델(judge_independent_model) ===")


def fake_judge(system: str, user: str, model: str) -> str:
    """API 대신 쓰는 가짜 채점 — 실제로는 이 플랫폼의 모델 호출 함수를 넘긴다."""
    print(f"    채점 호출 → {model}")
    return (
        '{"completeness": 4, "relevance": 4, "factual_consistency": 4, "explainability": 4, '
        '"reasoning": "근거가 적혀 있음"}'
    )


for writer in ("qwen-35b", "llama-8b"):
    monitor = PerformanceMonitor(
        output_checks=True,
        output_dir=str(_OUTPUT_DIR),
        enable_llm_judge=True,
        judge_model="qwen-35b",
        judge_call_fn=fake_judge,
        judge_sample_rate=1.0,
        judge_independent_model="exaone-7.8b",
    )
    now = time.time()
    monitor.record_task(
        create_taskresult(
            task_id="j",
            question="매출 보고서를 요약해줘",
            response=cases["정상 답"],
            start_time=now - 2,
            end_time=now,
            extra={"output_model": writer},
        )
    )
    scorer = report_data(monitor, locale="ko")["scorer"]
    print(
        f"  결과물을 쓴 모델 {writer:9s} → 실제 채점 {scorer['judge_model']}, 자기 답 채점={scorer['self_judged']}"
    )

# ===========================================================================
# 섹션 7: 성적표 · 파이프라인 실행 판정
# ===========================================================================
print("\n=== 섹션 7: 성적표(scorecard) · 실행 판정(evaluate_run) ===")
ok = {"A": {"score": 0.9, "passed": True}}
bad = {"A": {"score": 0.3, "passed": False}}
records = [
    EvalRecord(
        run_id=str(i),
        gates=ok if i % 4 else bad,
        scoring_version="1.4.0+output_checks",
        at=f"2026-12-{i + 1:02d}",
    )
    for i in range(12)
]
card = scorecard(records)
lo, hi = card["pass_rate_ci"]
print(
    f"  통과율 {card['pass_rate']:.0%} (95% 구간 {lo:.0%}–{hi:.0%}, n={card['samples']}) · 추세 {card['trend']}"
)
run = evaluate_run(
    [
        StageResult("요구사항", ok),
        StageResult("구현", bad),
        StageResult("구현", ok, attempt=2),
        StageResult("검토", ok),
    ]
)
print(
    f"  실행 통과={run['passed']} · 문제가 처음 생긴 단계={run['first_failing_stage']} · 다시 한 횟수={run['reworks']}"
)

print("\n결과 저장 완료: results/ch33_report_ko.html, ch33_fragment.html, ch33_report_data.json")
