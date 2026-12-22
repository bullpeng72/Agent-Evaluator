# SPEC-049: 다중턴 사용자 시뮬레이터 (합성 대화 생성)

**Phase:** P11 (경쟁 지형 분석 — 2026-12-22) · **상태:** Implemented (2026-12-22) · **의존성:** 없음(표준 라이브러리만 사용, 기존 `ConversationSession`을 그대로 소비)

> **구현 노트 (2026-12-22)**: `agent_evaluator/user_simulator.py` 신설 — `SimulatedPersona`/`SimulationConfig` + `simulate_conversation()`(REQ-2, REQ-3, REQ-6) + `to_conversation_session()`(REQ-4, 기존 `ConversationSession.add_turn()`을 그대로 호출) + `record_simulation_as_candidate()`(REQ-5, `datasets.golden_candidates.append_candidate()`를 그대로 호출). `tests/test_spec049_user_simulator.py`(10건)로 모든 Acceptance 기준 검증: `user_turn_fn`이 `None` 반환 시 즉시 종료(에이전트 재호출 없음) · `max_turns` 도달 종료 · `stop_phrases`/`stop_on_agent_phrases` · `to_conversation_session()` 결과가 수동 `add_turn()` 결과와 완전히 동일(`computed_at` 제외) · 콜백 예외 전파 · `max_turns=0` 등 경계 입력에서 `turn_count: 0`. ruff/mypy 0 new, 전체 스위트 6047 passed(변경 전 6024 대비 신규 23건=SPEC-049 10 + SPEC-050 13, 회귀 0 — 기존 36건 실패는 async/MCP 관련 사전 존재 실패, `git stash -u` 베이스라인 대조로 확인).

## Context

- 2026-12-22 세션에서 AI Agent 평가 경쟁 도구(LangSmith·Arize·Galileo·Braintrust·Patronus 등)를 조사한 결과, LangSmith가 2025-10 발표한 기능은 "대화가 끝나면 자동으로 멀티턴 평가가 돌고, 그 대화 자체는 합성 사용자 턴을 생성해 만든다"는 것이었다(`https://www.langchain.com/blog/insights-agent-multiturn-evals-langsmith` — "multi-turn evals run automatically once a conversation is complete"). 즉 경쟁 도구는 "사람이 쓴 대화를 채점"하는 단계를 넘어 "대화 자체를 합성해서 평가 범위를 넓히는" 단계로 가 있다.
- 이 SDK의 `agent_evaluator/core/trackers/conversation.py`(직접 확인, 전체 파일)는 `ConversationSession`/`ConversationMetrics`/`ConversationTurn`을 갖고 context_retention·topic_coherence·progressive_depth·session_completion 4개 지표를 계산하지만, **이미 일어난 대화를 수동으로 `add_turn()`해 넣는 것만 지원한다** — `grep -rn "simulate\|synthetic" agent_evaluator/core/trackers/conversation.py`가 아무것도 찾지 못한다(직접 확인). 대화 자체를 만드는 기능은 이 SDK 어디에도 없다 — `grep -rln "user_simulat\|simulate_user\|synthetic_turn" agent_evaluator/`도 공집합(직접 확인).
- 이 기능이 있으면 바로 연결되는 기존 인프라 두 곳(새 인프라를 더 짓지 않아도 됨):
  - `datasets/golden_candidates.py::append_candidate(question, response, trigger, ...)` — 합성 대화에서 나온 실패/저신뢰 사례를 골든셋 후보 큐에 바로 태울 수 있다(SPEC-043 REQ-4의 큐를 그대로 재사용).
  - `ConversationSession.compute_metrics()` — 시뮬레이션이 만든 턴을 그대로 넣으면 기존 4개 지표가 변경 없이 계산된다.
- 이 SDK가 이미 쓰고 있는 "호출자가 모델 호출 자체를 공급한다" 패턴(`LLMJudge(call_fn=...)`, `@agent_eval(score_fn=...)`)과 동일한 설계를 따르면, 이 모듈 자체는 어떤 LLM provider에도 하드 의존하지 않고 순수 제어 흐름만 담당할 수 있다.

## Goals

- 합성 사용자 페르소나/목표를 받아, 호출자가 공급한 "사용자 턴 생성 함수"와 "에이전트 턴 생성 함수"를 번갈아 호출하며 멀티턴 대화를 자동으로 만들어내는 순수 제어 흐름 함수.
- 생성된 대화를 기존 `ConversationSession`에 그대로 적재해, **기존 4개 지표 계산 로직을 한 줄도 바꾸지 않고** 평가 경로에 올리는 변환 함수.
- 생성된 대화(특히 목표 미달로 끝난 경우)를 `datasets/golden_candidates.py` 큐에 기록하는 선택적 헬퍼.
- 종료 조건(최대 턴 수, 사용자/에이전트 쪽 중단 문구)을 호출자가 선언적으로 제어할 수 있게 한다.

## Non-Goals

- **내장 LLM 호출** — 이 모듈은 사용자 역할을 연기할 모델을 자체적으로 호출하지 않는다. 호출자가 `user_turn_fn`(persona, history) -> str | None 콜백을 공급한다(LLMJudge의 `call_fn=` 패턴과 동일). SDK가 OpenAI/Anthropic 키를 새로 요구하지 않는다.
- **페르소나 자동 생성(LLM으로 "이런 사용자 유형들을 만들어줘")** — `SimulatedPersona`는 호출자가 직접 채우는 단순 데이터 구조. 페르소나 브레인스토밍 자체를 자동화하는 건 범위 밖(후속 스펙 후보).
- **Gate A/C 등 기존 점수 공식 변경** — 시뮬레이션이 만든 대화는 기존 `ConversationSession.compute_metrics()`·`create_taskresult()`가 그대로 채점한다. 새 채점 공식을 만들지 않는다(SPEC-046/047/048과 동일 원칙).
- **비동기/동시 다중 시뮬레이션 오케스트레이션** — 한 번의 `simulate_conversation()` 호출은 한 대화만 순차 진행한다. 여러 페르소나를 병렬로 돌리는 건 호출자가 자기 쪽에서 반복하면 되고(`for persona in personas: simulate_conversation(...)`), 이 스펙은 그 반복을 감싸는 배치 API를 추가하지 않는다.
- **LangSmith가 하는 "대화 종료를 자동 감지"** — 이 스펙은 호출자가 명시한 `max_turns`/중단 문구 또는 `user_turn_fn`이 `None`을 반환하는 것으로만 종료를 판단한다. "이 대화는 자연스럽게 끝났다"를 LLM으로 판정하는 자동 종료 감지는 범위 밖.

## Requirements

- **REQ-1**: 신규 모듈 `agent_evaluator/user_simulator.py` — `SimulatedPersona`(goal·persona·opening_message), `SimulationConfig`(max_turns·stop_phrases·stop_on_agent_phrases) 데이터클래스.
- **REQ-2**: `simulate_conversation(agent_turn_fn, persona, user_turn_fn, config=None) -> dict` — 한 턴씩 `user_turn_fn(persona, history)`로 사용자 발화를 받고, `agent_turn_fn(user_message, history)`로 에이전트 응답을 받아 교대로 쌓는다. `user_turn_fn`이 `None`을 반환하거나 중단 문구에 걸리거나 `max_turns`에 도달하면 멈춘다. 반환값은 `{"turns": [...], "ended_reason": "max_turns"|"user_stop"|"agent_stop"|"user_turn_fn_ended", "turn_count": int, "goal": str, "persona": str}`.
- **REQ-3**: `agent_turn_fn`/`user_turn_fn`이 예외를 던지면 그대로 전파한다(삼키지 않음) — 이 SDK의 `score_fn`/`completion_fn` 등 다른 콜백 훅과 동일한 "호출자 버그는 호출자에게 보인다" 원칙.
- **REQ-4**: `to_conversation_session(simulation, session_id, monitor=None, task_type="qa") -> ConversationSession` — 시뮬레이션 결과의 각 턴을 기존 `ConversationSession.add_turn()`에 그대로 적재해 반환. 호출자가 이후 `.compute_metrics()`를 그대로 호출할 수 있어야 한다(기존 경로 재사용, 신규 채점 없음).
- **REQ-5**: `record_simulation_as_candidate(simulation, log_path, *, trigger="simulation", task_id=None) -> dict` — `datasets.golden_candidates.append_candidate()`를 그대로 호출해, `question=persona.goal`, `response=`(마지막 에이전트 턴), `extra={"turn_count", "ended_reason"}`로 기록하는 얇은 어댑터. 새 큐 포맷을 만들지 않는다.
- **REQ-6**: 빈 `max_turns`(0 이하)·`user_turn_fn`이 첫 턴부터 `None`을 반환하는 경우 등 경계 입력에서 예외 없이 `turn_count: 0`을 반환해야 한다.

## Interface

```python
from agent_evaluator.user_simulator import (
    SimulatedPersona, SimulationConfig, simulate_conversation,
    to_conversation_session, record_simulation_as_candidate,
)

persona = SimulatedPersona(goal="환불 정책을 알아내고 실제로 환불을 요청한다", persona="참을성 없는 고객")

def user_turn_fn(persona, history):
    if not history:
        return "환불하고 싶은데 어떻게 해야 하나요?"
    if "번호" in history[-1]["agent"] and len(history) < 3:
        return "ORD-12345 입니다. 빨리 처리해주세요."
    return None  # 사용자가 더 할 말이 없으면 대화 종료

def agent_turn_fn(user_message, history):
    return my_agent(user_message)  # 평가 대상 에이전트

result = simulate_conversation(agent_turn_fn, persona, user_turn_fn, SimulationConfig(max_turns=6))
# {"turns": [...], "ended_reason": "user_turn_fn_ended", "turn_count": 2, ...}

session = to_conversation_session(result, session_id="sim-001")
metrics = session.compute_metrics()  # 기존 4개 지표 — 새 공식 없음

if metrics.session_completion < 0.5:
    record_simulation_as_candidate(result, "results/golden_candidates.jsonl", trigger="simulation_low_completion")
```

## Acceptance

- `user_turn_fn`이 `None`을 반환하면 그 즉시(에이전트를 다시 호출하지 않고) `ended_reason="user_turn_fn_ended"`로 멈춘다.
- `max_turns`에 도달하면 추가 호출 없이 `ended_reason="max_turns"`로 멈춘다.
- `stop_phrases`/`stop_on_agent_phrases`에 걸리면 해당 턴까지는 기록하고 멈춘다.
- `to_conversation_session()`이 만든 세션의 `compute_metrics()` 결과가, 같은 턴을 수동으로 `add_turn()`해 만든 세션의 결과와 완전히 동일하다(새 채점 경로가 아님을 보장).
- `agent_turn_fn`/`user_turn_fn`이 예외를 던지면 `simulate_conversation()` 밖으로 그대로 전파된다(삼키지 않음).
- `max_turns=0`, 빈 `persona.goal` 등 경계 입력에서 예외 없이 `turn_count: 0`을 반환한다.

## Compatibility

- 완전히 새로운 모듈 — 기존 `conversation.py`/`gates/*`/`decorators.py` 어떤 코드 경로도 수정하지 않는다.
- `datasets/golden_candidates.py`는 기존 함수(`append_candidate`)를 그대로 호출만 하고 수정하지 않는다.

## Rollout

Python API만 추가(SPEC-046/047/048과 동일하게 CLI 서브커맨드 없음). 구현 직후 테스트와 함께 바로 반영.

## Risks

- **합성 대화를 "진짜" 사용자 데이터처럼 착각할 위험** — `record_simulation_as_candidate()`가 기록하는 `trigger="simulation"`(또는 호출자 지정값)을 `golden_candidates.jsonl`에 남겨, 리뷰 시점에 합성 데이터임을 구분할 수 있게 한다. `GoldenSetBuilder`로 승격하는 것은 여전히 사람의 `review-candidates --accept` 단계를 거쳐야 한다(SPEC-043 REQ-4와 동일 안전장치, 변경 없음).
- **`user_turn_fn`을 실제 LLM으로 구현하는 호출자가 토큰 비용을 과소평가할 위험** — Interface 예시는 규칙 기반(결정적) `user_turn_fn`만 보여준다. 문서에 "LLM으로 구현할 경우 `judge_escalation`과 동일하게 비용이 든다"는 점을 명시한다.
