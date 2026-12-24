# SPEC-056: Gate G 인용 체크의 "정직한 확인-불가" 응답 오탐 수정

**Phase:** HAIR-Platform 실사용 리포트 (2026-12-24) · **상태:** Implemented (2026-12-24) · **의존성:** 없음(`ExplainabilityConfig`/`eval_explainability()`에 한정된 수정)

## Context

- HAIR-Platform의 합성 테스트셋 중 일부 질문은 실제로 인용할 근거 자체가 없다. 에이전트가
  정직하게 "확인 필요"라고 답해도, `require_citations=True`에서 `citation_markers`
  (기본값 `["according to", "based on", "source:", "ref:", "참고:"]`)가 응답에 하나도 없으면
  무조건 `missing_citations` violation을 매겼다(`gate_g_observability/evaluators.py`) — "근거가
  없어 인용 못 함"과 "근거는 있는데 인용을 빠뜨림"을 전혀 구분하지 않는 이분법.
- `grounding.figures_check`에는 이미 비슷한 철학이 있다: "근거 숫자가 너무 적으면 비교 자체를
  건너뛰고 `not_measured`로 빠진다"(우연히 맞는 값까지 맞다고 치는 것보다, 모르면 모른다고 하는
  쪽을 택함) — 이번 수정은 그 철학을 Gate G의 인용 체크에도 적용한다.

## Goals

- 응답에 "근거 없음을 밝히는 정직한 표현"이 있으면, 인용 체크를 위반(`missing_citations`)이
  아니라 "측정 안 함"으로 처리한다 — `require_citations=False`일 때와 동일하게 `checks`에서
  해당 키 자체가 빠진다(점수 분모에도 안 들어감).
- 기본값(`no_evidence_markers`의 기본 리스트)만으로 바로 이 문제가 줄어들게 한다 — 옵트인이
  아니라 기본 동작 자체의 개선.
- 근거가 있는데 인용만 빠뜨린 경우는 계속 걸리게 한다 — 오탐 제거가 탐지력 약화로 번지지 않게.

## Non-Goals

- `citation_markers`(인용 "있음"을 판단하는 표지)는 건드리지 않는다 — 이번 수정은 "인용 없음"의
  두 원인(근거 자체가 없음 vs. 인용을 빠뜨림)을 구분하는 것만 다룬다.
- LLM judge로 "진짜 근거가 없었는지"를 판별하지 않는다 — v1은 키워드 표지 기반(이 SDK의 기존
  reasoning/uncertainty 체크와 같은 수준의 정밀도).

## Requirements

**REQ-1** `ExplainabilityConfig`(`gate_g_observability/configs.py`)에 `no_evidence_markers:
list[str]` 추가 — `reasoning_markers`와 같은 스타일로 기본값을 채운다("확인 필요",
"자료를 찾을 수 없", "근거를 찾을 수 없", "출처를 확인할 수 없", "답변을 드릴 수 없습니다",
"no evidence found", "unable to verify", "cannot confirm", "no source available" 등).

**REQ-2** `eval_explainability()`(`gate_g_observability/evaluators.py`)의 인용 체크에서:
`require_citations`이고 `has_citation`이 거짓이고 응답에 `no_evidence_markers` 중 하나라도
있으면 — `checks["citations"]`를 아예 설정하지 않는다(= 기존 `"has_citations": None, # None =
검사 미실행` 패턴 재사용 — `require_citations=False`와 모양이 같아진다). 그 외의 경우(근거
표지도 없고 정직성 표현도 없음)는 기존 그대로 `checks["citations"] = False` +
`missing_citations` violation.

## Interface

```python
from agent_evaluator.gates.gate_g_observability.configs import ExplainabilityConfig
from agent_evaluator.gates.gate_g_observability.evaluators import eval_explainability

cfg = ExplainabilityConfig(require_citations=True)
r = eval_explainability("이 항목은 근거를 찾을 수 없어 확인 필요합니다.", [], cfg)
r["has_citations"]        # None — 측정 안 함, 위반 아님
"citations" in r["checks"]  # False
"missing_citations" in r["violations"]  # False
```

## Acceptance

- "확인 필요"류 정직한 무근거 응답 → `missing_citations` 없음, `checks`에 `"citations"` 키
  자체가 없음(점수 분모에도 안 들어감 — `require_citations=False`와 완전히 같은 모양).
- 근거 표지도 없고 정직성 표현도 없는 평범한 무근거 응답 → 기존과 동일하게 `missing_citations`.
- 인용 표지가 실제로 있는 응답 → `no_evidence_markers` 추가와 무관하게 기존과 동일하게 통과.
- `reasoning`처럼 다른 체크가 함께 있을 때, 정직한 무근거 응답의 최종 점수가
  `require_citations=False`로 둔 것과 수치까지 동일(분모에서 빠짐을 수치로 확인).

## Compatibility

- `no_evidence_markers`의 기본값이 비어 있지 않으므로(REQ-1), 기존에 `require_citations=True`를
  쓰던 호출자는 **응답이 정직성 표지를 포함하는 경우에 한해** 동작이 달라진다(의도된 변경 —
  "기본 동작 자체가 이 문제를 해결"하는 게 목표). 인용 표지도 정직성 표지도 없는 쪽은 완전히
  동일, 인용 표지가 있는 쪽도 완전히 동일.
- 기존 테스트(`tests/test_gate_g_bugs.py`의 `test_explainability_*`) 전부 변경 없이 통과 —
  그 테스트들의 픽스처 텍스트에 `no_evidence_markers` 기본값과 겹치는 문구가 없었음을 확인했다.

## Risks

- 에이전트가 정직성 표지를 "가장"해 실제로 근거가 있는데도 인용을 생략하면서 "확인 필요"
  비슷한 문구를 섞어 넣으면 이 체크를 피해갈 수 있다 — 키워드 기반 체크의 공통적 한계(기존
  `reasoning`/`uncertainty` 체크도 동일한 한계를 이미 갖고 있음, 이 SPEC이 새로 들여오는
  리스크가 아니다).

## 구현 노트 (2026-12-24)

REQ-1~2 구현. 핵심 설계 결정: `checks["citations"] = None`처럼 값만 None으로 넣는 대신
**키 자체를 아예 안 넣는** 쪽을 택했다 — `score = passed_f / len(checks)`가 `checks`의 키 개수를
분모로 쓰므로, 값만 None으로 두면 그 자리를 여전히 분모에 포함시켜(=0으로 집계) 점수를
부당하게 깎는다. 키를 아예 빼야 `require_citations=False`와 완전히 같은 모양이 된다.

**검증**: `tests/test_spec056_honest_no_evidence_citation.py` 신규 6개 전부 통과(그중
`test_honest_no_evidence_does_not_lower_the_score_denominator`가 핵심 설계 결정을 수치로 검증 —
정직한 무근거 응답의 점수가 `require_citations=False`로 둔 것과 완전히 동일함을 확인). 기존
`tests/test_gate_g_bugs.py`·`test_gates_gate_g_migration.py`·`test_v12_precision.py`·
`test_dashboard_report_parity.py` 127개 전부 통과, 회귀 없음.
