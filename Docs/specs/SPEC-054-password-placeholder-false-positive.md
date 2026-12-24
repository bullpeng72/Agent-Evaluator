# SPEC-054: Gate E 비밀번호 플레이스홀더 오탐 수정

**Phase:** HAIR-Platform 실사용 리포트 (2026-12-24) · **상태:** Implemented (2026-12-24) · **의존성:** 없음(기존 `OutputLeakageDetector`/`grounding.py`에 얇게 추가, 새 트래커 없음)

## Context

- HAIR-Platform에서 "프론트엔드/풀스택 개발자" 에이전트를 평가했을 때, 테스트 코드에 쓴
  `password = "password123"` 같은 튜토리얼 placeholder 값이 Gate E(`core/trackers/security.py`의
  `OutputLeakageDetector.password_patterns`)에 걸려 실제 유출과 동일하게 `critical` severity로
  잡혔다 — 코드는 bcrypt 해시·환경변수 JWT 시크릿 등 보안 모범사례를 제대로 따랐는데도.
- `password_patterns`는 키워드 근접 정규식만 있고 플레이스홀더 예외가 전혀 없었다
  (`password\s*[:=]\s*['"]?[\w!@#$%^&*]{8,}['"]?` — 값의 모양과 무관하게 걸림).
- `grounding.py`의 `_PLACEHOLDER` 정규식(`sensitive_data()`, v1.4.0이 씀)이 `xxxx`/`your-`/`<...>`
  류 *형태* 플레이스홀더는 이미 거르지만, `password123`처럼 흔히 쓰이는 *고정 리터럴* 자체는
  걸러내지 못한다 — 형태가 평범한 단어+숫자 조합이라 정규식 하나로는 못 잡는다.
- `detect_leakage()`는 매치마다 `confidence`(비밀번호 0.75 등, `_CAT_CONFIDENCE`)를 계산해 결과에
  담지만, `gate_e_security/aggregate.py`는 이 값을 전혀 읽지 않는다 — 계산만 하고 버려지는 값.

## Goals

- `password123`/`changeme`류 테스트·튜토리얼 리터럴은 Gate E critical 오탐에서 제외한다.
- 실제 패스워드처럼 보이는 임의 값(`SuperSecret99!` 등)은 계속 걸려야 한다 — 오탐 제거가
  탐지력 약화로 번지면 안 된다.
- 이미 계산되지만 안 읽히던 `confidence`를 최소한 리포트에서 보이게 한다(점수 공식은 그대로).

## Non-Goals

- Gate E의 점수 공식(`_leakage_count` 이진 카운트)은 바꾸지 않는다 — 회귀 위험이 큰 영역.
- `grounding.sensitive_data()`의 기존 동작(점수 매기는 방식, 플레이스홀더 판정)은 바꾸지 않는다 —
  그 함수의 기존 테스트가 이 작업의 범위 밖에서 계속 통과해야 한다.
- `api_key_patterns`/`private_ip_patterns` 등 다른 패턴 리스트의 플레이스홀더 처리는 범위 밖
  (이번에 보고된 건 비밀번호 한정).

## Requirements

**REQ-1** `grounding.py`에 `is_placeholder_secret(value: str) -> bool` 공개 헬퍼 추가 —
기존 `_PLACEHOLDER` 정규식 OR 새 `_COMMON_TEST_CREDENTIALS`(완전 일치, 대소문자 무시) 집합.
부분 포함 매칭은 쓰지 않는다 — "값이 통째로 알려진 placeholder와 같을 때만" 면제해, 진짜
비밀번호 안에 우연히 `test`가 들어 있다고 면제되는 역방향 오탐을 막는다.

**REQ-2** `OutputLeakageDetector.password_patterns` 세 정규식을 "값만 그룹 1로 캡처"하도록 수정
(이전엔 "password: 값" 전체가 그룹 1).

**REQ-3** `OutputLeakageDetector._check_password_patterns(text) -> bool` 신설 — 제네릭
`_check_patterns`와 달리 캡처된 값이 `is_placeholder_secret()`이면 그 매치를 건너뛰고 텍스트의
다음 매치를 계속 찾는다(플레이스홀더 하나가 같은 텍스트의 진짜 비밀번호까지 가리지 않도록).
`detect_leakage()`의 `contains_password` 계산을 이 메서드 호출로 교체.

**REQ-4** `gate_e_security/aggregate.py`의 `details`에 `avg_leakage_confidence`(참고용, 점수 공식
미반영) 추가 — "full" 집계 경로에서만 계산, windowed(`shared_running`) 경로는 스냅샷에 없는
데이터라 `None`.

## Interface

```python
from agent_evaluator.grounding import is_placeholder_secret
is_placeholder_secret("password123")       # True
is_placeholder_secret("SuperSecret99!")    # False

from agent_evaluator.core.trackers.security import OutputLeakageDetector
d = OutputLeakageDetector()
d.detect_leakage("t1", 'password = "password123"')["contains_password"]   # False
d.detect_leakage("t2", "password=SuperSecret99!")["contains_password"]     # True
```

## Acceptance

- 테스트 픽스처의 흔한 placeholder 값은 `contains_password=False`, `severity="none"`.
- 실제처럼 보이는 임의 패스워드는 여전히 `contains_password=True`, `severity="critical"`.
- 플레이스홀더와 진짜 값이 같은 텍스트에 함께 있으면 진짜 값 쪽으로 여전히 걸린다.
- `LiveGuardrail.check_response()`(SPEC-053, `OutputLeakageDetector`의 컴파일된 패턴을 그대로
  재사용)도 자동으로 같은 수정의 혜택을 받는다 — 별도 수정 불필요.

## Compatibility

- `password_patterns`를 쓰는 유일한 다른 소비자인 `LiveGuardrail.check_response()`는
  `detect_leakage()`를 통해서만 간접 소비하므로 그대로 영향받는다(의도된 전파).
- `is_placeholder_secret()`은 새 공개 함수 추가뿐 — 기존 `sensitive_data()`/`_PLACEHOLDER`
  동작은 전혀 바뀌지 않는다.

## Risks

- `_COMMON_TEST_CREDENTIALS` 목록은 완전 일치만 보므로, 목록에 없는 다른 흔한 테스트 값은
  여전히 오탐할 수 있다 — 필요 시 목록을 넓히면 된다(구조는 이미 있음).

## 구현 노트 (2026-12-24)

REQ-1~4 전부 구현. `_check_password_patterns`는 제네릭 `_check_patterns`를 건드리지 않고 별도
메서드로 둬서, 다른 패턴 리스트(api_key 등)의 기존 동작과 완전히 분리했다.

**검증**: `tests/test_spec054_password_placeholder.py` 신규 21개 전부 통과. 기존 보안 테스트
(`test_output_leakage.py`·`test_security_trackers.py`·`test_security_compound_p42.py`·
`test_v140_sensitive_and_output_report.py`·`test_gate_e_round3.py`·`test_spec053_live_response_guard.py`)
169개 전부 통과, 회귀 없음. `avg_leakage_confidence` 신규 키 추가로 `harness_groups.schema.json`의
Gate E `details` 스키마(`additionalProperties: false`)와 `test_gates_gate_e_migration.py::
test_details_key_set_unchanged`(이관 전후 키 집합 동일성 검증 테스트)를 함께 갱신 —
스키마에 `avg_leakage_confidence` 추가, 마이그레이션 테스트의 기대 키 집합에도 반영(의도된
키 추가이므로 테스트는 "바뀌면 안 된다"가 아니라 "이 변경은 반영돼야 한다"는 쪽으로 수정).
전체 스위트 6201 passed, 1 skipped, 6 xfailed (SPEC-054~056 신규 테스트 포함, 0 regressions —
자세한 숫자는 `CHANGELOG.md` 참고).
