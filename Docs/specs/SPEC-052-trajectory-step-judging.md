# SPEC-052: 궤적(trajectory) 단계별 LLM 판정 (Agent-as-a-Judge 대응)

**Phase:** P11 (경쟁 지형 분석 — 2026-12-22) · **상태:** Implemented (2026-12-22) · **의존성:** 없음(기존 `LLMJudge`의 budget/sampling/disable 게이트·provider 디스패치 인프라를 그대로 재사용, 새 인프라 없음)

> **구현 노트 (2026-12-22)**: `integrations/llm_judge.py`에 `judge_trajectory(task_id, question, tool_calls, final_response, context=None, force=False)` 공개 메서드 추가(REQ-1) — `judge_pairwise()`의 "새 공개 메서드 + 병렬 provider 디스패치" 패턴을 그대로 복제: `_call_judge_trajectory` → `_call_claude_trajectory`/`_call_openai_trajectory`/`_call_generic_trajectory`(REQ-3), `_parse_trajectory_response`(JSON 파싱, `trajectory_quality` 0–5 클램프 + `flagged_steps` 검증), `_TRAJECTORY_SYSTEM_PROMPT`/`_build_trajectory_user_message`/`_extract_trajectory_step`(REQ-2, tool_calls 전체를 1회 프롬프트로 직렬화 — `max_context_chars`로 절단). 비용은 기존 `_estimate_cost`/`_pricing` 재사용(REQ-4). `tool_calls`가 비면 API 미호출(`{"skipped": True, "reason": "no_tool_calls"}`). `self.trajectory_results: list[dict]` 신설(REQ-5, `pairwise_results`와 동일 자리). `monitor.py::generate_report()`에 `llm_judge_pairwise` 노출 블록 바로 아래 동일 패턴으로 `extra_metrics["llm_judge_trajectory"]` 추가(REQ-6). `reporting/insights.py`에 `_trajectory_judgment_section`(opt-in, `extra_metrics.llm_judge_trajectory` 없으면 `None`) + `insights.trajectory_judgment = {n_judged, avg_quality, worst_tasks}` 신설(REQ-7) — `insights.schema.json`에 스키마 추가, `test_insights_schema.py`에 시나리오 2건(있음/없음) 추가. `tests/test_spec052_trajectory_judging.py`(27건)로 Acceptance 전부 검증(빈 tool_calls 즉시 skip·API 미호출·sample_rate/budget/연속오류 게이트 재사용·`judge()`/`judge_pairwise()` 결과 오염 없음·파싱 엣지케이스·Gate 점수 불변). ruff 1033→1033(신규 0), mypy 211→211(신규 0, 186개 소스파일). 전체 스위트 6131 passed(6102+27+2, 회귀 0). 아티팩트 재발행 없음(SDK 코드 직접 커밋).

> **후속 수정 (2026-12-22, 리포트 품질 감사)**: `insights.trajectory_judgment` 신설 시 CLAUDE.md 자체의
> "인사이트 섹션 추가" 체크리스트 (4)단계(`comprehensive_report.py` 렌더)를 빠뜨려, 이 섹션이 JSON
> `extra_metrics.insights`에는 있지만 HTML 리포트에는 전혀 노출되지 않았음(`grep` 전수 검사로 발견).
> `comprehensive_report.py::_build_trajectory_judgment()` 신설 — judge_robustness 패턴을 따라
> `id="trajectory-judgment"` 카드(평균 quality 0–5, worst-N 표: task/quality/judge reasoning/flagged
> steps)를 `evgrp-stats`("Statistical rigor") 증거그룹에 배선 + `_TOC_LABELS`에 "Trajectory" 추가.
> `tests/test_spec052_trajectory_judging.py::TestReportRender`(4건: 렌더됨/flagged 스텝 표시됨/데이터
> 없으면 비표시/TOC 라벨) 추가 — 전체 31 passed. CLAUDE.md의 insights 키 인벤토리에도 `trajectory_judgment`
> 추가(이전엔 누락).

## Context

- Arize의 "Agent-as-a-Judge" 패턴은 에이전트의 **최종 출력뿐 아니라 중간 의사결정(각 tool-call/reasoning 스텝)**을 LLM이 단계별로 판정한다 — "이 스텝이 목표 달성에 필요했는가", "이 도구 선택이 적절했는가" 같은 질문.
- 이 SDK의 `LLMJudge.judge()`(`agent_evaluator/integrations/llm_judge.py:477`)는 `question`/`response`/`context`만 받아 **최종 응답**만 판정한다 — 직접 확인(`_call_judge`가 `question, response, context`만 프롬프트에 넣음, `llm_judge.py:1072-1102`).
- `insights.trajectories`(`reporting/insights.py:5545` `_trajectories_section`)는 `tool_calls`/`chain_steps`/`agent_interactions`를 `parse_span_timeline()`으로 파싱하지만, 반환 필드는 `n_spans`/`total_ms`/`critical_path`/`bottleneck`/`total_cost_usd`/`total_tokens`뿐 — **순수 타이밍·비용 통계**이며 LLM이 각 스텝의 "결정 품질"을 판정하는 로직은 전혀 없음(직접 확인, `insights.py:5559-5566`).
- 결론: 이 SDK에는 **중간 tool-call 시퀀스를 LLM이 단계별로 채점하는 기능이 없다** — 진짜 코드 갭.
- 선례: `judge_pairwise()`(`llm_judge.py:657`)가 `judge()`와 별개의 공개 메서드 + `_call_pairwise_judge`/`_call_claude_pairwise`/`_call_openai_pairwise`/`_call_generic_pairwise` provider 디스패치 세트를 **새로 추가**해 기존 `judge()`의 프롬프트/스코어링을 전혀 건드리지 않고 공존시켰다(`llm_judge.py:1104-1131`). 이 패턴을 그대로 재사용한다.
- `pairwise_results: list[dict]`(인스턴스 속성, `llm_judge.py` `__init__`)이 쌓이면 `monitor.py::generate_report()`가 이를 걸러 `extra_metrics["llm_judge_pairwise"]`로 자동 노출한다(직접 확인, `monitor.py:3709-3718`) — 호출자가 수동으로 extra_metrics에 꽂을 필요가 없는 선례.

## Goals

- 에이전트의 `tool_calls` 시퀀스 + 최종 응답을 **한 번의 LLM 호출**로 판정해, 전체 궤적에 대한 `trajectory_quality`(0–5) 점수와, 문제가 있다고 판단된 스텝들의 `step_index`/`reasoning`을 받는다.
- `judge()`/`judge_pairwise()`와 동일한 비용·샘플링·연속오류 비활성화 게이트를 재사용한다(새 예산 체계 없음).
- 결과를 `insights`에 **기존 `trajectories`(타이밍) 섹션과 나란히**, 새 Gate 점수 없이 노출한다.

## Non-Goals

- 스텝 단위로 N번 개별 LLM 호출을 하지 않는다(비용 폭증 방지) — 전체 시퀀스를 하나의 프롬프트로 직렬화해 1회 호출.
- Gate A–G의 어떤 점수 공식도 바꾸지 않는다 — `trajectory_quality`는 순수 진단/인사이트용이며 Gate F/G 점수에 섞이지 않는다.
- 실시간(툴 호출 도중) 판정이 아니다 — 배치/사후(task 완료 후) 호출 전용. 실시간 차단은 범위 밖(`LiveGuardrail`의 몫).
- `MAST`/`failure_taxonomy`처럼 고정된 실패 모드 분류 체계를 새로 만들지 않는다 — 자유 형식 `reasoning` 텍스트 + 숫자 점수만.

## Requirements

**REQ-1** `LLMJudge`에 공개 메서드 `judge_trajectory(task_id, question, tool_calls, final_response, context=None, force=False) -> dict` 추가.
- `tool_calls`: `TaskResult.tool_calls`와 동일한 형식(`list[dict]`) — 각 항목에서 `tool_name`/`tool`/`name`(이 순서로 탐색, `ToolCallAnalyzer.analyze_execution`과 동일한 키 우선순위), `parameters`/`args`, `result`/`output`, `success`를 추출.
- 반환 키: `task_id`, `scores: {trajectory_quality: float 0-5}`, `flagged_steps: list[{step_index, tool_name, reasoning}]`, `reasoning`(전체 요약), `model`, `cost_usd`, `skipped`, `error`.
- `judge()`와 동일하게 `sample_rate`/`budget_per_day`/`_disabled_reason`/`_consecutive_errors` 게이트를 그대로 통과(새 게이트 추가 없음, 기존 인스턴스 상태 재사용).

**REQ-2** 프롬프트는 질문 + 직렬화된 tool_calls 시퀀스(스텝 인덱스·도구명·인자 요약·결과 요약·성공 여부) + 최종 응답을 한 번에 넣고, JSON으로 `{"trajectory_quality": <0-5>, "flagged_steps": [{"step_index": int, "reasoning": str}], "reasoning": str}`를 받는다. `tool_calls`가 비어 있으면(0개) API를 호출하지 않고 `{"skipped": True, "reason": "no_tool_calls"}`를 즉시 반환.

**REQ-3** provider 디스패치는 `judge_pairwise()`와 동일한 모양으로 신설: `_call_judge_trajectory(task_id, question, tool_calls, final_response, context, *, _model=None)` → `_call_claude_trajectory`/`_call_openai_trajectory`/`_call_generic_trajectory`. 기존 `_call_judge`/`_call_pairwise_judge`의 프롬프트·파싱 로직은 전혀 수정하지 않는다(완전히 새로운 병렬 경로).

**REQ-4** 비용 계산은 기존 `self._pricing`/토큰 집계 헬퍼를 그대로 재사용(새 가격표 없음).

**REQ-5** `LLMJudge.__init__`에 `self.trajectory_results: list[dict] = []` 신설(`pairwise_results`와 동일한 자리·패턴). `judge_trajectory()` 호출마다 `{**result, "question":..., "tool_calls": tool_calls, "final_response": final_response}`를 append(미래의 export/분석 대비, `llm_judge_pairwise`의 이력 보존 패턴 그대로).

**REQ-6** `monitor.py::generate_report()`에 `llm_judge_pairwise` 노출 블록(`monitor.py:3709-3718`) 바로 아래, 동일 패턴으로 `extra_metrics["llm_judge_trajectory"] = [...]`(skipped 제외) 추가.

**REQ-7** `reporting/insights.py`에 opt-in 섹션 `trajectory_judgment` 신설 — `extra_metrics.llm_judge_trajectory`가 있으면, task_id별 `trajectory_quality`/`flagged_steps`를 평균·최저 N개 뽑아 `insights.trajectory_judgment = {"avg_quality": float, "worst_tasks": [...]}`로 요약. 없으면 섹션 자체가 `null`(기존 섹션들과 동일한 "없으면 생략" 원칙). **Gate 점수 계산에는 전혀 관여하지 않는다.**

## Interface

```python
judge = LLMJudge(model="claude-haiku-4-5-20251001")
result = judge.judge_trajectory(
    "task_1", question="...",
    tool_calls=[{"name": "search", "parameters": {"q": "..."}, "result": "...", "success": True}, ...],
    final_response="...",
)
# result["scores"]["trajectory_quality"] -> 0-5
# result["flagged_steps"] -> [{"step_index": 1, "tool_name": "search", "reasoning": "..."}]
```

## Acceptance

- `tool_calls=[]` → API 미호출, `{"skipped": True, "reason": "no_tool_calls"}`.
- 샘플링/예산/연속오류 게이트가 `judge()`와 동일하게 적용됨(동일 인스턴스 상태 공유 확인).
- `judge_trajectory()` 호출이 기존 `judge()`/`judge_pairwise()`의 결과·비용 집계를 오염시키지 않음(별도 리스트).
- `extra_metrics.llm_judge_trajectory`가 없는 기존 결과 JSON에 대해 `insights.trajectory_judgment is None`, 다른 모든 섹션 불변.
- `extra_metrics.llm_judge_trajectory`가 있어도 `harness_groups.*.score`가 전혀 바뀌지 않음(회귀 테스트).

## Compatibility

- 전부 opt-in(새 공개 메서드 호출 + opt-in insights 섹션) — 기존 `@agent_eval`/`judge()`/`judge_pairwise()` 호출자는 영향 없음.

## Rollout

- `judge_trajectory()` + provider 디스패치 + `monitor.py`/`insights.py` 배선 + 테스트 → 사용자 승인 후 구현.

## Risks

- 프롬프트에 tool_calls 전체를 직렬화하면 컨텍스트 길이가 커질 수 있음 — `max_context_chars`(기존 `judge()`의 컨텍스트 절단 한도)를 재사용해 tool_calls 직렬화 결과도 동일하게 절단.
- `result`/`output` 필드가 매우 길거나(대용량 파일 내용 등) 민감 정보를 포함할 수 있음 — v1에서는 그대로 프롬프트에 포함(캐싱/민감정보 마스킹은 범위 밖, 호출자가 사전에 다듬어 전달).
