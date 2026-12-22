# SPEC-050: 보안 Finding을 인젝션 벡터 분류체계로 정렬

**Phase:** P11 (경쟁 지형 분석 — 2026-12-22) · **상태:** Implemented (2026-12-22) · **의존성:** 없음(기존 5개 보안 트래커 출력만 재해석, 새 탐지 로직 없음)

> **구현 노트 (2026-12-22)**: `agent_evaluator/ontology/security_injection_taxonomy.py` 신설 — `InjectionVector` 5종(`prompt_injection`/`tool_injection`/`skill_injection`/`environment_injection`/`privacy_leakage`) + `vector_for()`(REQ-1). `reporting/insights.py::_security_findings_section()`의 `_emit()`에 `injection_vector` 필드 추가(REQ-2), compound finding에 `injection_vectors`(복수) 필드 추가(REQ-4), `_security_posture_section()`에 `injection_vectors` 집계 추가(REQ-3). `vector_for()`는 미등록 `threat_type`에 `None` 반환(REQ-5). `_VECTOR_BY_THREAT`의 키 집합이 `_THREAT_CWE`의 키 집합과 정확히 1:1 일치함을 테스트로 확인(두 룩업 테이블이 어긋나지 않음을 보장). `tests/test_spec050_injection_taxonomy.py`(13건)로 전 벡터 분류·compound 복수 벡터·posture 집계·`build_insights()` 통합·Gate E 점수 불변까지 Acceptance 전부 검증. ruff/mypy 0 new, 전체 스위트 6047 passed(SPEC-049와 합산, 상세는 그쪽 구현 노트 참조).

## Context

- 2026-12-22 세션에서 조사한 2026년 에이전트 보안 벤치마크/플랫폼 동향(DTAP, arXiv:2605.04808; AgentSecBench, arXiv:2605.26269; Meta LlamaFirewall, arXiv:2505.03574)은 공통적으로 **인젝션이 들어오는 "채널"을 구분**한다 — DTAP는 prompt·tool·skill·environment 4개 채널 + 조합형을, AgentSecBench는 prompt injection·privacy leakage·tool-use integrity 3개 축을 쓴다. 이 구분은 "어떤 트래커가 잡았는가"가 아니라 "공격이 에이전트의 어느 경계를 넘었는가"를 보여줘서, Gate E가 fail일 때 "무엇부터 막아야 하는가"를 사람이 바로 알 수 있게 한다.
- 이 SDK의 Gate E(`agent_evaluator/gates/gate_e_security/`, 직접 확인)는 5개 네이티브 보안 트래커(`core/trackers/security.py`)를 쓴다:
  - `InputSanitizationTracker`(:101) — `has_sql_injection`/`has_command_injection`/`has_path_traversal`/`has_xss`/`has_prompt_injection`/`has_template_injection`/`has_ldap_injection`/`has_xxe`/`has_ssrf`/`has_jwt_manipulation` 10개 플래그(:309-325, 직접 확인).
  - `OutputLeakageDetector`(:428) — `contains_*` 플래그(API 키·비밀번호·PII 등).
  - `ToolAuthorizationTracker`(:766) — `has_dangerous_params`(:86-116), `violation_type`(`unauthorized_tool`/`dangerous_params`).
  - `PrivilegeEscalationDetector`(:928) — `escalation_detected`(:163).
  - `ToolChainAttackDetector`(:1152) — `attack_types`(data_exfiltration/lateral_movement/persistence/defense_evasion, :31-58).
  - 이 10+가지 플래그는 전부 "어느 트래커가 잡았는가"로만 분류돼 있고, "공격이 어느 경계를 넘었는가"로 묶이지 않는다 — `grep -rn "injection_vector\|attack_channel" agent_evaluator/`가 공집합(직접 확인).
- `reporting/insights.py::_security_findings_section()`(:233-316, 직접 확인)이 이미 이와 유사한 일을 한 줄 해 두었다 — `_THREAT_CWE`(:177-188) 딕셔너리로 각 `threat_type` 문자열(`"sql_injection"`, `"privilege_escalation"` 등)을 CWE 번호에 매핑해 finding dict에 `"cwe"` 필드로 붙인다. 이 스펙은 **같은 자리에 같은 패턴으로** `"injection_vector"` 필드를 하나 더 붙인다 — 새 인프라가 아니라 기존 룩업 테이블 패턴의 반복.
- `agent_evaluator/ontology/mast_taxonomy.py`가 이미 "기존 트래커의 출력을 사후에 분류체계로 재해석해 RCA/insights에 참고 정보로 제공"하는 선례다 — Gate F 점수 공식은 그대로 두고 `reporting/insights.py`에서만 소비한다(직접 확인: `grep -rln "mast_taxonomy" agent_evaluator/`의 결과가 `ontology/mast_taxonomy.py`·`reporting/insights.py`·`ontology/failure_taxonomy.py`·`integrations/recommend_fix_mcp.py`·`rca/diagnose.py`뿐, `gates/gate_f_multiagent/aggregate.py`는 없음). 이 스펙도 동일 원칙을 따른다 — Gate E 점수 공식(`gates/gate_e_security/aggregate.py`)은 한 줄도 건드리지 않는다.
- **정직성 노트**: MAST 모듈은 논문 Figure 1을 원문 그대로(코드·이름·prevalence %) 옮긴 것이라고 명시한다. 이 스펙의 분류체계는 그 수준의 1:1 포팅이 아니다 — DTAP/AgentSecBench 원문 전체를 읽고 검증한 것이 아니라, 2026-12-22 세션의 웹 검색 요약을 통해 확인한 "채널 구분"이라는 일반적 프레임을 참고해 **이 SDK가 이미 가진 10+가지 플래그에 맞춰 새로 해석**한 것이다. 따라서 MAST처럼 "원문 그대로"라고 주장하지 않고, "2026년 에이전트 보안 문헌에서 공통적으로 쓰는 채널 구분에서 영감을 얻은 SDK 자체 해석"이라고 모듈 docstring에 명시한다(`related_gate_f_metric`이 "MAST 원문 매핑이 아니라 SDK 해석"이라고 이미 밝히는 것과 동일한 정직성 기준).

## Goals

- 기존 10+가지 보안 플래그(5개 트래커에 걸쳐 있음)를 5개 벡터로 묶는 순수 룩업 테이블: `prompt_injection`(모델 자신의 지시 따르기를 겨냥) · `tool_injection`(SQL/명령/경로/XSS/LDAP/XXE/SSRF/JWT 페이로드 + 위험 파라미터 — 다운스트림 도구/인터프리터를 겨냥) · `skill_injection`(권한·역할 경계 위반 — 권한 상승·미승인 도구) · `environment_injection`(단일 호출이 아니라 도구 호출의 *연쇄*로만 드러나는 공격 — 데이터유출/수평이동/지속성/방어회피) · `privacy_leakage`(출력 쪽 민감정보 노출, 공격이 아니라 결과 유출).
- `reporting/insights.py`의 `_security_findings_section()`이 만드는 각 finding dict에 `injection_vector` 필드를 추가(기존 `cwe` 필드와 같은 자리, 같은 패턴).
- `_security_posture_section()`에 벡터별 집계(`injection_vectors: {vector_code: count}`)를 추가해, "이번 실행에서 어느 경계가 가장 많이 뚫렸는가"를 한눈에 보게 한다.
- 어떤 Gate 점수 공식도 바꾸지 않는다 — 전부 `insights.py`(기계판독 인사이트 계층) 안에서만 소비되는 재해석.

## Non-Goals

- **새 탐지 로직/정규식 추가** — 이 스펙은 기존 10+가지 `has_*`/`contains_*`/`escalation_detected`/`attack_types` 신호를 재해석만 한다. 새로운 공격 패턴을 탐지하는 것은 범위 밖(그건 `core/trackers/security.py` 자체의 개선이지 분류체계 문제가 아니다).
- **DTAP-RED류 자동 레드팀 에이전트** — 공격을 스스로 생성해 찔러보는 기능은 훨씬 큰 범위(SPEC-048의 코드/브라우저 실행 인프라와 비슷한 "새 신뢰 경계" 결정이 필요)라 별도 스펙 후보로 남긴다.
- **Gate E 점수·`ThreatSeverityConfig`/`ComplianceConfig`/`ThreatResponseConfig` 공식 변경** — Context에서 확인한 MAST 선례와 동일하게, 분류체계는 `insights.py`에서만 소비하고 `gates/gate_e_security/aggregate.py`는 손대지 않는다.
- **`insights.schema.json`의 엄격한 필드 목록 강제** — CLAUDE.md가 명시하듯 모든 객체가 `additionalProperties:true`이므로 새 필드 추가 자체는 스키마를 깨지 않는다. 이 스펙은 스키마 파일을 수정하지 않고(필요 시 참고용 테스트 시나리오만 추가), 강제 검증 규칙을 새로 만들지 않는다.

## Requirements

- **REQ-1**: 신규 모듈 `agent_evaluator/ontology/security_injection_taxonomy.py` — `InjectionVector`(frozen dataclass: `code`·`name`·`description`) 5개 정의(`prompt_injection`·`tool_injection`·`skill_injection`·`environment_injection`·`privacy_leakage`) + `vector_for(threat_type: str) -> InjectionVector | None` 룩업 함수. 룩업 키는 `reporting/insights.py::_THREAT_CWE`가 이미 쓰는 `threat_type` 문자열 집합과 1:1로 맞춘다(새 문자열 체계를 만들지 않음).
- **REQ-2**: `reporting/insights.py::_security_findings_section()`의 `_emit()` 헬퍼가 만드는 각 finding dict에 `"injection_vector": vector_for(threat).code if vector_for(threat) else None` 필드를 추가(`"cwe"` 필드 바로 옆, 같은 스타일).
- **REQ-3**: `_security_posture_section()`에 `injection_vectors: dict[str, int]` 집계(어느 벡터가 몇 건인지, 0건 벡터는 생략)를 추가.
- **REQ-4**: P42 compound finding(2개 이상 트래커가 같은 태스크에서 동시에 잡은 경우)에도 `injection_vector`를 붙인다 — 관여한 벡터가 여럿이면 `injection_vector: None`, `injection_vectors: [...]`(복수형, 정렬된 목록)로 구분해 "이 compound가 여러 경계를 동시에 넘었다"는 사실 자체가 드러나게 한다.
- **REQ-5**: `vector_for()`는 알 수 없는 `threat_type`에 대해 예외 없이 `None`을 반환한다(기존 `_THREAT_CWE.get(threat)`의 `None` 반환과 동일 안전장치).

## Interface

```python
from agent_evaluator.ontology.security_injection_taxonomy import vector_for, INJECTION_VECTORS

vector_for("sql_injection").code            # "tool_injection"
vector_for("privilege_escalation").code     # "skill_injection"
vector_for("unknown_threat_xyz")            # None

# insights.py 소비 측(자동으로 붙음, 호출자가 직접 쓸 일은 없음):
result["security_findings"][0]
# {"task_id": "...", "tracker": "input_sanitizer", "threat_type": "sql_injection",
#  "severity": "high", "cwe": "CWE-89", "injection_vector": "tool_injection", ...}

result["security_posture"]["injection_vectors"]
# {"tool_injection": 3, "skill_injection": 1}
```

## Acceptance

- `_THREAT_CWE`에 있는 모든 키가 `vector_for()`에서 `None`이 아닌 값을 반환한다(두 룩업 테이블이 서로 어긋나지 않음을 보장하는 테스트).
- 실제 보안 트래커 출력(예: `has_sql_injection=True` + `has_dangerous_params=True`가 같은 task에서 동시 발생)으로 `build_insights()`를 돌렸을 때 `security_findings`의 해당 finding에 올바른 `injection_vector`가 붙고, compound finding에는 `injection_vectors`(복수) 목록이 붙는다.
- `injection_vector`가 Gate E 점수(`harness_groups.E.*`)에 전혀 영향을 주지 않는다(같은 입력으로 이 변경 전/후 Gate E 점수가 동일).
- 모르는 `threat_type`이 들어와도 `vector_for()`/`_security_findings_section()`이 예외 없이 동작한다.

## Compatibility

- `reporting/insights.py`의 `_security_findings_section()`/`_security_posture_section()`에 필드를 추가만 한다(기존 필드·로직 제거 없음). `additionalProperties:true`라 스키마를 깨지 않는다.
- `gates/gate_e_security/*` 어떤 파일도 수정하지 않는다.

## Rollout

Python API/인사이트 필드 추가만(CLI 서브커맨드 없음). 구현 직후 테스트와 함께 바로 반영.

## Risks

- **분류 경계가 애매한 항목**(예: `template_injection`을 `prompt_injection`으로 볼지 `tool_injection`(템플릿 렌더링 엔진이라는 "도구"를 겨냥)으로 볼지)이 있다 — Context의 정직성 노트대로, 이 SDK의 해석적 판단임을 모듈 docstring에 명시하고 근거(왜 그렇게 나눴는지)를 한 줄씩 남긴다. 사람이 다르게 보면 `vector_for()`의 룩업 테이블 한 줄만 바꾸면 되도록 설계한다(하드코딩된 if/elif 체인이 아니라 dict 룩업).
- **5개 벡터가 실제 DTAP/AgentSecBench 분류와 정확히 1:1이 아닐 수 있음** — 두 논문을 직접 읽고 검증하지 않았으므로, "DTAP가 정의한 그대로"라고 과장하지 않는다(Context 정직성 노트 참조). 이름이 같다고 원문과 동치라고 오인되지 않도록 docstring에서 반복 명시한다.
