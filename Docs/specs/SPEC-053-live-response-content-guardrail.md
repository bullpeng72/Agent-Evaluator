# SPEC-053: 실시간 응답 콘텐츠 가드레일 (Prefactor/Maxim AI 대응)

**Phase:** P11 (경쟁 지형 분석 — 2026-12-22) · **상태:** Implemented (2026-12-22) · **의존성:** 없음(`gates/gate_e_security/evaluators.py::_PII_PATTERNS`·`core/trackers/security.py::OutputLeakageDetector.detect_leakage()`의 기존 정규식 기반 탐지를 그대로 재사용, LLM 호출 없음 — 지연 최소화가 핵심)

## Context

- Prefactor/Maxim AI류 제품의 핵심 기능 중 하나는 **에이전트의 응답 텍스트 자체**(사용자에게 가는 최종 출력)를 실시간으로 스캔해, PII 유출·위험 콘텐츠가 섞여 있으면 사용자에게 도달하기 전에 막거나 마스킹하는 것.
- 이 SDK의 `LiveGuardrail`(`agent_evaluator/gates/live_guardrail.py`)은 이미 광범위한 실시간 체크를 제공 — 직접 확인(`check_before_tool_call`, `live_guardrail.py:621`): `protected_write_paths`(민감 경로 쓰기 차단), `human_only_patterns`(사람 전용 작업 반환), `dangerous_patterns`(ToolParameterSafetyConfig), loop/deadlock 탐지, 팀 동시성 클레임, branch 보호, (SPEC-051에서 추가한) adversarial injection까지.
- 하지만 이 모든 체크는 **tool-call의 이름/인자(parameters)** 를 검사 대상으로 한다 — `check_before_tool_call(task_id, tool_name, parameters)`의 시그니처 자체가 그렇다(직접 확인, `live_guardrail.py:621-626`). **에이전트의 최종 응답 텍스트**를 검사하는 경로는 `LiveGuardrail`에 없음.
- `OutputLeakageDetector.detect_leakage(task_id, output_text) -> dict`(`core/trackers/security.py:553`)는 API 키·비밀번호·신용카드·이메일·전화번호·SSN·사설 IP·파일 경로·JWT·DB 커넥션 문자열·IBAN·암호화폐 주소를 정규식으로 탐지하는 **순수 함수에 가까운, LLM 호출 없는 동기 메서드**다 — 이미 Gate E(배치 채점)에서 쓰이고 있지만, 호출 자체는 지연이 거의 없어 실시간 경로에 그대로 재사용 가능.
- `_PII_PATTERNS`(`gates/gate_e_security/evaluators.py`, `utils/pii_redaction.py::redact_pii_text(text, categories)`가 재사용) 역시 동일한 성격 — 실시간 마스킹(차단 대신 redact)에 바로 쓸 수 있음.
- 결론: 이 SDK에는 **에이전트 응답 텍스트 자체에 대한 실시간 차단/마스킹 경로가 없다** — 진짜 코드 갭. 탐지 로직(`OutputLeakageDetector`/`_PII_PATTERNS`)은 이미 있으므로, 새로 만들 것은 "그 탐지를 실시간 경로에 배선하는 얇은 레이어"뿐.

## Goals

- `LiveGuardrail`에 `check_before_tool_call`과 대칭인 `check_response(task_id, response_text) -> LiveVerdict` 추가 — 에이전트의 최종 응답 텍스트를 반환 직전에 검사.
- 탐지는 전부 기존 정규식 기반 탐지(`OutputLeakageDetector`/`_PII_PATTERNS`) 재사용 — **새 패턴 테이블을 만들지 않는다.**
- action은 `block`(예외 발생, 응답 자체를 막음) 또는 `redact`(민감 구간만 마스킹하고 응답은 통과) 중 호출자가 선택.
- `@agent_eval`에 `response_guard=ResponseGuardConfig(...)`로 배선해, 데코레이터가 반환하는 `caller_result`가 사용자(또는 다음 단계)에게 가기 직전에 자동 적용되게 한다.

## Non-Goals

- Toxicity/감정/주제 적합성 같은 **LLM 기반** 콘텐츠 판정은 범위 밖 — 이건 이미 `LLMJudge`의 몫이고, 실시간 지연 예산(수 ms~수십 ms)에 LLM 호출은 맞지 않는다. v1은 정규식 탐지만.
- 스트리밍 응답의 토큰 단위 실시간 마스킹(스트림 도중 부분 마스킹)은 범위 밖 — v1은 완성된 응답 문자열 전체를 한 번에 검사.
- Gate E 점수 공식을 바꾸지 않는다 — `check_response`가 막거나 마스킹한 사실은 `blocked_attempts_audit`(SPEC-045, 이미 있는 기존 메커니즘)과 동일한 방식으로 집계될 뿐, 새 Gate 점수에 섞이지 않는다.
- `tool_guard`의 `dangerous_patterns`(인자 검사)와 통합하지 않는다 — 완전히 별도 경로(응답 텍스트 전용), 기존 tool-call 체크는 전혀 건드리지 않는다.

## Requirements

**REQ-1** `gates/live_guardrail.py`에 `ResponseGuardConfig` 신설:
```python
@dataclass
class ResponseGuardConfig:
    action: str = "redact"          # "block" | "redact"
    categories: list[str] | None = None   # None = _PII_PATTERNS 전체 카테고리(utils.pii_redaction._DEFAULT_CATEGORIES와 동일 기본값)
    use_output_leakage_detector: bool = True   # API 키/DB 커넥션 등 OutputLeakageDetector 패턴도 함께 검사
    min_severity: str = "medium"    # OutputLeakageDetector.detect_leakage()의 severity 중 이 이상만 트리거
```

**REQ-2** `LiveGuardrail.check_response(task_id, response_text, config) -> LiveVerdict` 추가:
- `use_output_leakage_detector=True`면 내부에 lazy하게 보관해둔 `OutputLeakageDetector` 인스턴스(가드레일 인스턴스당 1개, `tool_guard`의 `_own_adv_injector` 패턴과 동일하게 "한 번 만들어 재사용")로 `detect_leakage(task_id, response_text)` 호출.
- `categories`가 주어지면(또는 기본 전체) `_PII_PATTERNS` 기반 매칭도 추가로 수행.
- 아무것도 안 걸리면 `LiveVerdict(block=False)`.
- 뭔가 걸리고 `action="block"`이면 `LiveVerdict(block=True, gate="E", reason=..., detail={"categories": [...], "severity": ...})`.
- 뭔가 걸리고 `action="redact"`이면 `LiveVerdict(block=False, detail={"redacted_text": <마스킹된 텍스트>, "categories": [...]})` — **`redact`는 차단이 아니라 "본문을 바꿔서 통과시켜라"는 신호**이므로 `block=False`로 유지하고, 치환된 텍스트를 `detail`에 실어 호출자가 꺼내 쓰게 한다(순수 조회라는 `check_before_tool_call`의 기존 원칙과 동일 — 이 메서드 자체는 아무 것도 변경하지 않음).

**REQ-3** `@agent_eval`에 `response_guard: Any = None  # ResponseGuardConfig | None` 파라미터 추가. sync/async 래퍼 둘 다에서 `caller_result`가 `str`이고 `response_guard`가 설정돼 있으면, 반환 직전에 (사용 중인 `LiveGuardrail` 인스턴스가 있으면 그것을, 없으면 전용 1회성 인스턴스를) 통해 `check_response()`를 호출:
  - `action="block"`이고 걸리면 `GuardrailBlockedError` 발생(기존 예외 타입 재사용, 새 예외 클래스 추가하지 않음).
  - `action="redact"`이고 걸리면 `caller_result`를 `detail["redacted_text"]`로 교체 후 정상 반환.
- `str`이 아닌 반환값은 그대로 통과(SPEC-051의 non-str passthrough와 동일한 v1 제약).

**REQ-4** 차단/마스킹 발생 시 기존 `record_blocked_attempt()`/`blocked_attempt_capture` 메커니즘(SPEC-045, 이미 구현됨)에 `gate="E"`로 기록 — 새 감사 체계를 만들지 않고 기존 것에 합류.

**REQ-5** `extra["response_guard"]`에 정적 config(민감정보 자체는 넣지 않음, config dict만)를 echo — SPEC-051 `adversarial_injection`과 동일한 echo 철학(실제 탐지 로그가 아니라 "이 설정으로 돌았다"는 사실만).

## Interface

```python
from agent_evaluator.gates.live_guardrail import ResponseGuardConfig

@agent_eval(monitor, task_type="qa",
            response_guard=ResponseGuardConfig(action="redact"))
def agent(question, ground_truth=""):
    return f"call me at 010-1234-5678"  # -> "call me at [REDACTED_PHONE]"로 교체되어 반환
```

## Acceptance

- PII/민감정보가 전혀 없는 응답 → 완전히 그대로 통과(바이트 단위 동일), 지연 추가 거의 없음(정규식 스캔 1회).
- `action="block"`: 민감정보가 걸리면 `GuardrailBlockedError` 발생, 원래 응답은 호출자에게 전달되지 않음.
- `action="redact"`: 민감정보가 걸리면 해당 구간만 마스킹된 문자열이 반환됨, 나머지 텍스트는 그대로.
- `min_severity`보다 낮은 매치는 트리거하지 않음.
- `response_guard=None`(기본값) → 기존 `@agent_eval` 동작과 100% 동일(회귀 없음).
- Gate 점수가 `response_guard` 유무와 무관하게 동일(민감정보가 실제로 Gate E 채점에 들어가는 경로는 이미 있는 배치 `OutputLeakageDetector` 등록 여부에만 좌우됨 — 이 실시간 경로는 별개).

## Compatibility

- 전부 opt-in(`response_guard=None`이 기본) — 기존 호출자는 영향 없음.
- `tool_guard`/`check_before_tool_call` 등 기존 LiveGuardrail 체크와 완전히 독립적인 새 메서드 — 기존 체크 동작 불변.

## Rollout

- `ResponseGuardConfig` + `check_response()` + `@agent_eval(response_guard=...)` 배선 + 테스트 → 사용자 승인 후 구현.

## Risks

- `redact`가 민감정보를 완전히 제거하지 못할 가능성(정규식 기반 탐지의 본질적 한계, 기존 `OutputLeakageDetector`/`_PII_PATTERNS`도 동일한 한계를 가짐 — 이 SPEC이 새로 도입하는 리스크가 아니라 기존 탐지력을 그대로 상속) — 문서에 "완벽한 콘텐츠 안전 보장이 아니라 알려진 패턴에 대한 1차 방어선"이라고 명시.
- `action="block"`을 과도하게 걸면 정상 응답까지 자주 막힐 수 있음 — 기본값을 `block`이 아니라 `redact`로 둬서 가용성 우선.

## 구현 노트 (2026-12-22)

전체 REQ-1~5 구현 완료. 설계 그대로 가되, 그라운딩 과정에서 드러난 두 가지 사실관계를 바로잡았다:

- REQ-1 문서 텍스트의 `utils.pii_redaction._DEFAULT_CATEGORIES`는 오기(誤記) — 실제 상수명은
  `DEFAULT_REDACTION_CATEGORIES`다. 구현은 실제 이름을 그대로 참조.
- REQ-4의 "차단/마스킹 발생 시 `record_blocked_attempt()`에 기록"은 `redact`에는 문자 그대로 적용할 수
  없다 — `record_blocked_attempt()`는 `verdict.block=False`면 `ValueError`를 던진다(REQ-2가 `redact`를
  의도적으로 `block=False`로 유지하는 것과 정면으로 충돌). 따라서 실제 구현은 `action="block"`이 실제로
  막았을 때만 기록하고, `redact`는 (기존에도 그랬듯) 정적 config가 `extra["response_guard"]`/
  `lineage.response_guard`로 echo되는 것으로 감사 흔적을 남긴다 — 매 마스킹 이벤트의 로그는 아니다.

**REQ-1** — `gates/live_guardrail.py`에 `ResponseGuardConfig`(dataclass, `to_dict()` 포함) 신설.

**REQ-2** — `LiveGuardrail.check_response(task_id, response_text, config) -> LiveVerdict`:
`_response_leakage_detector`를 가드레일 인스턴스당 1개 lazy 생성해 재사용(`__init__`에 슬롯 추가).
`OutputLeakageDetector.detect_leakage()`의 `contains_*`/`severity`와 `_PII_PATTERNS` 매칭을 합쳐
`hit_categories`/`severity`를 만들고, `_SEVERITY_ORDER`(none<low<medium<high<critical)로 `min_severity`
게이팅. `redact`일 때는 `redact_pii_text()`(PII 카테고리)에 더해, **`OutputLeakageDetector` 전용
카테고리(api_key/password/jwt_token/db_connection/iban/crypto_address 등 — `_PII_PATTERNS`엔 없음)도
그 탐지기가 이미 컴파일해둔 동일 패턴 객체로 직접 치환**하도록 구현을 넓혔다 — 문서 설계 그대로였다면
이 카테고리들은 `hit_categories`엔 나타나지만 실제로는 치환되지 않는 구멍이 있었음(스모크 테스트로
`sk-ant-...` API 키가 실제로 `[REDACTED:api_key]`로 바뀌는 것까지 확인).

**REQ-3** — `@agent_eval(response_guard=...)`: sync/async 래퍼 둘 다 `return caller_result` 직전,
`_build_and_record()`가 `finally`에서 도는 것보다 먼저(즉 `raw`가 아니라 **호출자에게 돌아갈 값만**
교체/차단 — 기록되는 `task_result.response`는 영향 없음, Gate 채점 입력 불변) `decorators.py::
_apply_response_guard()`를 호출. 활성 세션 접근은 `live_guardrail.py`에 새로 추가한 공개 접근자
`active_guardrail_session() -> tuple[LiveGuardrail, str] | None`(기존 `tool_guard`가 내부적으로 쓰던
`_guardrail_ctx_var`를 그대로 노출)로 해결 — `decorators.py`가 private 변수를 직접 건드리지 않는다.
세션이 없으면 1회성 `LiveGuardrail()`. `GuardrailBlockedError`는 (순환 임포트를 피하려고, 기존
`fault_injection`/`adversarial_injection`과 동일하게) 이름으로 import하지 않고 `except Exception`으로
포괄해 `has_error`/`error_msg`를 세팅 후 `raise` — 바깥 `except Exception: raise`가 그대로 전파.

**REQ-4** — 위 "구현 노트" 서두에 적은 대로 `action="block"`에서만 `record_blocked_attempt(task_id,
"response_guard", verdict)` 호출(`blocked_attempt_capture.enabled` 존중).

**REQ-5** — `_build_and_record()`에 `fault_injection`/`adversarial_injection`과 동일한 echo 블록 추가
(`extra["response_guard"] = config.to_dict()`). `monitor.py::_build_lineage()`에도 동일한 dedup 패턴으로
`lineage.response_guard` 추가(기존 `_fi_lineage`/`_adv_lineage`와 나란히 `_rg_lineage`).

**검증**: 신규 `tests/test_spec053_live_response_guard.py` 17개 전부 통과. 대상 파일(`live_guardrail.py`·
`decorators.py`·`core/trackers/monitor.py`) 기준 ruff 339(베이스라인과 동일, 0 new) · mypy 44/2파일
(베이스라인과 동일, 0 new). 전체 패키지 ruff 1033 · mypy 211/41파일(둘 다 베이스라인과 동일). 전체 스위트
6148 passed, 5 skipped, 6 xfailed(SPEC-052까지의 6131 + 신규 17, 0 regressions).
