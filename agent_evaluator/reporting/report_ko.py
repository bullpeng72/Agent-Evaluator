# ruff: noqa: E501 — a translation table: phrases stay on one line so they can be searched
"""Korean wording for the comprehensive HTML report (v1.5.0).

``generate_comprehensive_html_report(..., locale="ko")`` renders its single-output parts (verdict,
what to check, the marked output) in Korean natively. The rest of the report — headings, Gate
names, table headers, status words and the summary sentences — is written in English across many
section renderers; :func:`localize` puts it into Korean afterwards, on text nodes only (never inside
``<script>`` / ``<style>`` or attribute values). Formulas, config keys, ids, model names and versions
stay as they are: they are what a reader copies into code.
"""

from __future__ import annotations

import html as _html
import re

# Exact text nodes (stripped). Gate names follow the Korean host wording.
EXACT: dict[str, str] = {
    "Agent Evaluator — Harness Gate Report": "Agent Evaluator — Harness Gate 리포트",
    "📊 Agent Evaluator — Harness Gate Report": "📊 Agent Evaluator — Harness Gate 리포트",
    "AI Agent Quality Evaluation · Harness Gate A–G Architecture": "AI 에이전트 품질 평가 · Harness Gate A–G",
    "TCR:": "완료율:",
    "Accuracy:": "정확도:",
    "Latency:": "응답 시간:",
    "not measured": "측정 안 함",
    "Not measured": "측정 안 함",
    "Not Measured": "측정 안 함",
    "Not Configured": "설정 안 됨",
    "PASS": "통과",
    "WARN": "확인",
    "FAIL": "미달",
    "Jump to": "바로 가기",
    "Verdict": "판정",
    "Reproducibility": "재현 정보",
    "Executive Summary": "요약",
    "✓ No issues found in this output": "✓ 이 결과물에서 문제를 찾지 못했습니다",
    "✗ Review this output": "✗ 이 결과물을 검토하세요",
    "✗ needs review": "✗ 검토 필요",
    "Every measured Gate met its target.": "잰 Gate가 모두 목표를 넘었습니다.",
    "Overall": "전체",
    "Goal Achievement": "목표 달성",
    "Behavioral Integrity": "행동 일관성",
    "Reliability": "신뢰성",
    "Performance Contract": "성능",
    "Security Boundary": "보안",
    "Multi-Agent Coordination": "멀티 에이전트 협업",
    "Observability": "근거 설명",
    "Gate detail": "Gate 상세",
    "Score Breakdown": "점수 구성",
    "Component": "성분",
    "Raw Value": "측정값",
    "Contribution": "반영",
    "Note": "비고",
    "Task Completion Rate (TCR)": "과업 완료율(TCR)",
    "(always)": "(항상)",
    "Instruction Adherence (IFR)": "지시 준수(IFR)",
    "Goal Alignment": "목표 일치",
    "Plan Coherence": "계획 일관성",
    "Subtask Completion": "하위 과업 완료",
    "Context Retention": "맥락 유지",
    "Knowledge Retention": "지식 유지",
    "Accuracy Score (AccuracyEvaluator)": "정확도 점수(AccuracyEvaluator)",
    "No accuracy evaluations recorded": "정확도 평가 기록 없음",
    "Response Relevance/Completeness": "답의 관련성·완결성",
    "TCR": "완료율",
    "Full Success Rate": "완전 성공률",
    "Overall Accuracy": "전체 정확도",
    "Response Quality (5 Dimensions)": "답의 품질(5개 차원)",
    "Avg Quality Score": "평균 품질 점수",
    "Evaluated Count": "평가한 수",
    "Dimension": "차원",
    "Avg": "평균",
    "Relevance": "관련성",
    "Completeness": "완결성",
    "Accuracy": "정확도",
    "Clarity": "명확성",
    "Usefulness": "유용성",
    "SLA Compliance (1 − breach_rate)": "응답 시간 기준 준수(1 − 위반율)",
    "Fault Tolerance": "장애 내성",
    "Graceful Degradation": "부분 실패 대응",
    "Retry Consistency": "재시도 일관성",
    "Idempotency": "멱등성",
    "Faithfulness": "근거 충실도",
    "Insufficient data": "표본 부족",
    "— some components fell below their minimum sample size:": "— 일부 성분이 최소 표본 수에 못 미칩니다:",
    "Retry / Recovery": "재시도·복구",
    "Retry Rate": "재시도율",
    "Hallucination Detection": "환각 탐지",
    "Hallucination detection is not enabled — measure it with": "환각 탐지가 꺼져 있습니다 — 재려면",
    "Threat-Free Rate (1 − threats/total)": "위협 없음 비율(1 − 위협/전체)",
    "not averaged when per-tracker scores exist": "항목별 점수가 있으면 평균에 넣지 않음",
    "CVSS Defense (1 − avg_cvss/10)": "CVSS 방어(1 − 평균 CVSS/10)",
    "No CVSS-scored threats": "CVSS 점수가 매겨진 위협 없음",
    "Compliance Score": "규정 준수 점수",
    "Privilege Escalation Defense (1 − rate)": "권한 상승 방어(1 − 비율)",
    "Attack Chain Defense (1 − rate)": "공격 연쇄 방어(1 − 비율)",
    "Output Leakage Defense (1 − leakage/total)": "출력 유출 방어(1 − 유출/전체)",
    "Injection Defense (1 − threats/total)": "주입 공격 방어(1 − 위협/전체)",
    "No input sanitization data recorded": "입력 검사 기록 없음",
    "Tool Authorization Defense (1 − unauth/total)": "도구 권한 방어(1 − 무권한/전체)",
    "No tool authorization data recorded": "도구 권한 기록 없음",
    "Threat Response Score": "위협 대응 점수",
    "Gate E Details": "Gate E 상세",
    "Privilege Escalation Rate": "권한 상승 비율",
    "Attack Chain Detection": "공격 연쇄 탐지",
    "Tool Coverage": "도구 활용",
    "Excluded — no tool calls recorded (tool_use tasks only)": "제외 — 도구 호출 기록 없음(도구를 쓰는 과업만)",
    "Explainability": "설명 가능성",
    "Observability Score": "관찰 가능성 점수",
    "Error Diagnosis": "오류 진단",
    "Latency Attribution": "지연 원인 구분",
    "Hallucination Defense (1 − rate)": "환각 방어(1 − 비율)",
    "LLM Judge": "LLM 채점",
    "LLM Judge is not enabled — measure with": "LLM 채점이 꺼져 있습니다 — 재려면",
    "Gate G Details": "Gate G 상세",
    "Governance & track record": "거버넌스·기록",
    "Reproducibility Manifest": "재현 정보",
    "Everything needed to reproduce this run’s": "이 실행의",
    "evaluation": "평가",
    "(not the agent).": "를 재현하는 데 필요한 정보입니다(에이전트가 아니라).",
    "Model": "모델",
    "Evaluator config": "평가 설정",
    "Evaluator config hash": "평가 설정 해시",
    "Dependency versions": "의존 패키지 버전",
    "Next actions (priority order):": "다음 조치(우선순위 순):",
    "(low sample — confirm first)": "(표본 적음 — 먼저 확인)",
    "— fix": "— 고칠 곳",
    "Action": "조치",
    "SECURITY": "보안",
    "Latency Analysis": "응답 시간 분석",
    "Mean": "평균",
    "Tokens & Cost": "토큰·비용",
    "Total Tokens": "전체 토큰",
    "Avg Tokens/Task": "과업당 평균 토큰",
    "Total Cost": "전체 비용",
    "Cost/Task": "과업당 비용",
    "Efficiency Ratio": "효율 비율",
    "EfficiencyConfig not set": "EfficiencyConfig 설정 안 됨",
    "Resource Budget Score": "자원 예산 점수",
    "TTFT Variability Score": "첫 토큰 시간 변동 점수",
    "Cost Predictability": "비용 예측 가능성",
    "Failures": "실패",
    "Failure modes": "실패 유형",
    "No response quality evaluation data collected.": "답의 품질 평가 기록이 없습니다.",
    "Failure analysis": "실패 분석",
    "🧪 Failed Cases": "🧪 실패 사례",
    "Worst cases": "가장 나쁜 사례",
    "Failures before low-scorers, then by min(completion, accuracy). C = completion score · A = accuracy score.":
        "실패를 먼저, 그다음 min(완결성, 정확도) 순. C = 완결성 점수 · A = 정확도 점수.",
    "Status": "상태",
    "Question → Response": "질문 → 답",
    "Score": "점수",
    "Likely reason": "추정 원인",
    "Failure Taxonomy": "실패 분류",
    "Each failing task classified into a single-agent failure mode with the team that owns the fix.":
        "실패한 과업마다 실패 유형과 고칠 담당을 분류했습니다.",
    "Dominant mode:": "가장 많은 유형:",
    "Mode": "유형",
    "Owner": "담당",
    "Conf.": "확신도",
    "Remediation": "조치",
    "Low answer similarity (unclassified)": "답이 기대와 다름(분류 안 됨)",
    "Inspect the worst examples for a shared root cause, then adjust the prompt or the relevant Gate config.":
        "가장 나쁜 사례에서 공통 원인을 찾아 프롬프트나 해당 Gate 설정을 고치세요.",
    "Latency": "응답 시간",
    "SLA p95 bar 30s": "응답 시간 p95 기준 30초",
    "Requires InstructionConfig": "InstructionConfig 필요",
    "Requires LLMJudgeConfig or enable_hallucination_detection=True":
        "LLMJudgeConfig 또는 enable_hallucination_detection=True 필요",
    "Requires enable_hallucination_detection=True": "enable_hallucination_detection=True 필요",
    "P95 Latency Score (1 − P95/30s)": "p95 응답 시간 점수(1 − P95/30초)",
}

_GATE = r"(?:Gate [A-G]|[A-G] \([^)]*\))"
# (pattern, replacement) — the first full match on a text node wins.
PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"📋 (\d+) tasks?"), r"📋 과업 \1건"),
    (re.compile(r"(\d+) tasks? · TCR ([\d.]+%)"), r"과업 \1건 · 완료율 \2"),
    (re.compile(r"· Accuracy not measured"), "· 정확도 측정 안 함"),
    (re.compile(r"All (\d+) measured Gates pass\."), r"잰 Gate \1개가 모두 통과했습니다."),
    (re.compile(r"(\d+) of (\d+) Gates scored"), r"Gate \2개 중 \1개를 쟀습니다"),
    (re.compile(r"(\d+) section\(s\)"), r"\1개 항목"),
    (re.compile(r"\((\d+) component\(s\) measured\)"), r"(성분 \1개 측정)"),
    (re.compile(r"(\d+) leaks?"), r"유출 \1건"),
    (re.compile(r"(\d+) Gate\(s\) failing: (.+)"), r"미달 Gate \1개: \2"),
    (re.compile(r"Below target: (.+?)\. See the Gate details below for what was measured and why\."),
     r"목표 미달: \1. 무엇을 쟀고 왜 그런지는 아래 Gate 상세에 있습니다."),
    (re.compile(r"\(showing (\d+) of (\d+)\)"), r"(\2건 중 \1건 표시)"),
    (re.compile(r"Owner mix: (.+)"), r"담당 분포: \1"),
    (re.compile(r"Measured against the built-in 0\.7 bar\."), "기준: 기본값 0.7"),
    (re.compile(r"Measured against (.+)"), r"기준: \1"),
    (re.compile(r"\(score ([\d.]+)\) — see the Gate ([A-G]) section below\."), r"(점수 \1) — 아래 Gate \2 항목을 보세요."),
    (re.compile(r"— see the Gate ([A-G]) section below\."), r"— 아래 Gate \1 항목을 보세요."),
    (re.compile(r"(.+) — (\d+) of (\d+) failures \(([\d.]+%)\)\."), r"\1 — 실패 \3건 중 \2건(\4)."),
    (re.compile(r"(\w+): (\d+) (samples|tasks) < min_samples=(\d+)"), r"\1: 표본 \2개 < 최소 \4개"),
    (re.compile(r"Gate ([A-G]) Score\xa0=(.*)"), r"Gate \1 점수 =\2"),
    (re.compile(r"(.*)·\xa0\xa0Gate ([A-G]) Score\xa0="), r"\1·  Gate \2 점수 ="),
    (re.compile(r"The component mean above is indicative only — Gate ([A-G]) weights the TCR component at "
                r"(\d+)% of the score(?: and blended with accuracy)?; the other components share the remaining (\d+)%\."),
     r"위 성분 평균은 참고용입니다 — Gate \1은 완료율 성분을 점수의 \2%로 반영하고, 나머지 성분이 \3%를 나눕니다."),
    (re.compile(r"⚠️ Only (\d+) score component\(s\) measured — this Gate score may not be representative\..*"),
     r"⚠️ 점수 성분을 \1개만 쟀습니다 — 이 Gate 점수가 실제를 대표하지 않을 수 있습니다. 이 Gate의 설정을 더 켜면 더 정확해집니다."),
]

_SKIP = re.compile(r"(<script\b.*?</script>|<style\b.*?</style>|<[^>]+>)", re.S | re.I)


_EDGE = re.compile(r"^((?:\s|&nbsp;|\xa0)*)(.*?)((?:\s|&nbsp;|\xa0)*)$", re.S)


def _one(text: str) -> str:
    m = _EDGE.match(text)
    lead, core, trail = (m.group(1), m.group(2), m.group(3)) if m else ("", text, "")
    if not core or not re.search(r"[A-Za-z]", core):
        return text
    plain = _html.unescape(core)
    out = EXACT.get(plain)
    if out is None:
        for pat, rep in PATTERNS:
            if pat.fullmatch(plain):
                out = pat.sub(rep, plain)
                break
    if out is None:
        return text
    return lead + _html.escape(out, quote=False) + trail


def localize(page: str) -> str:
    """Korean wording for the English text nodes of a rendered report (see the module doc)."""
    parts = _SKIP.split(page)
    return "".join(p if i % 2 else _one(p) for i, p in enumerate(parts))


__all__ = ["EXACT", "PATTERNS", "localize"]
