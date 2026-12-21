# SPEC-046: Gate 신뢰도 게이팅 (사람 판정과 안 맞는 Gate 자동 배제)

**Phase:** P10 (실 운영 피드백 — HAIR-Platform 실측) · **상태:** Implemented (2026-12-22) · **의존성:** 없음 (기존 `gate_calibration.calibrate_gates()`/`calibrate_by_group()` 출력을 그대로 소비만 함, 새 외부 의존성 없음)

> **구현 노트 (2026-12-22)**: `agent_evaluator/gate_calibration.py`에 `gate_trust()`(+ `TRUST_KAPPA_MIN`/`TRUST_MIN_SAMPLES` 상수) 신설 — REQ-1~6 전부 구현, 기존 함수는 한 줄도 수정하지 않음. `tests/test_spec046_gate_trust.py`(16건)로 경계값(표본 수 `<`/`==`, kappa `>=`/`None`)·`excluded`/`untested` 상호배타성·`overall_trusted`·malformed 입력·range 밖 설정 `ValueError`·`calibrate_gates()` 실제 리포트와의 통합까지 전부 검증. ruff/mypy 0 new, 전체 스위트 5956 passed(변경 전 대비 신규 16건 추가, 회귀 0) — 기존 36건 실패(`test_session_types.py`/`test_violation_search_mcp.py` 등, async/MCP 관련)는 이 변경과 무관한 사전 존재 실패임을 `git stash`로 베이스라인 대조해 확인.

## Context

- 이 스펙은 agent-evaluator를 실제로 운영에 쓰는 외부 프로젝트(HAIR-Platform, 별도 리포)의 실측 데이터에서 나왔다. 해당 프로젝트의 `src/hair_platform/evaluation_calibration.py:199-224`(2026-12-17, 운영 표준 "EVD-04")가 직접 확인한 내용:
  - 상수 `KAPPA_MIN = 0.6`, `QUARTER_MIN_SAMPLES = 30`.
  - 함수 `trust(conn, days=90)`가 자체 `calibration()` 결과(이 SDK의 `calibrate_by_group()`를 호출해 만든 것, `evaluation_calibration.py:168-169,214`)의 Gate별 `{n, kappa}`를 보고, `n < QUARTER_MIN_SAMPLES or kappa is None`이면 `ok: None`(판단 보류 — 표본 부족), 그 외엔 `ok: kappa >= KAPPA_MIN`으로 "이 Gate를 등급 판단의 증거로 쓸 수 있는가"를 판정.
  - 반환값에 `excluded`(= `ok is False`인 Gate id 목록)와 `overall_ok`를 둬서, 호출부(화면·분기 리뷰)가 "신뢰 못 할 Gate는 증거에서 뺀다"는 운영 결정을 내릴 수 있게 함.
  - 5분 TTL 캐시(`_trust_cache`, `evaluation_calibration.py:204-213`)는 그 프로젝트의 DB 커넥션별 캐싱 관심사라 이 스펙 범위 밖(Non-Goals 참조).
- 이 SDK의 `agent_evaluator/gate_calibration.py`(직접 확인, 전체 256줄)는 `calibrate_gates()`(:131-194)로 Gate별 `n`/`kappa`/`agreement`/`false_pass_rate`/`suggested_threshold`까지는 계산하지만, **"이 kappa 수준이면 이 Gate를 믿어도 되는가"를 판정하는 함수 자체가 없다** — `grep -in "trust|exclude|kappa_min"`을 이 파일 전체에 돌려도 `_kappa()`(순수 계산 함수, :104) 한 곳 외엔 아무것도 없다(직접 확인).
- `calibrate_by_group()`(:202-218)는 이미 전체(`"overall"`)와 슬라이스별(`"groups"`) 리포트를 함께 낸다 — 이 스펙의 `gate_trust()`는 그 둘 중 아무 리포트(`calibrate_gates()` 반환 형식 — `{"gates": {...}}`을 가진 dict)나 받아 그 위에 신뢰 판정만 얹는, SPEC-022가 `LLMJudgeCalibration`을 설계한 것과 동일한 "기존 계산 결과를 소비만 하는 순수 추가 레이어" 패턴을 따른다.
- `Docs/specs/README.md`의 "작업 원칙" 2번("해결책을 쓰기 전에 그 변경이 영향을 미치는 모든 소비처를 먼저 grep")에 따라 `calibrate_gates`/`calibrate_by_group`의 기존 호출부를 확인: `grep -rn "calibrate_gates\|calibrate_by_group" agent_evaluator/ tests/` 결과 `gate_calibration.py` 자신의 정의와 `tests/test_gate_calibration.py`(기존 테스트)뿐 — `insights.py`/`cli/gate.py`/`quick_eval.py` 등 코어 스코어링 경로 어디에도 연결돼 있지 않다(직접 확인). 즉 이 두 함수는 현재 **완전히 독립된 오프라인 분석 도구**이고, 이 스펙이 추가하는 `gate_trust()`도 같은 성격을 유지한다 — 코어 Gate 점수·`evaluate_gate_scores()`·`HarnessEvaluationGate` 어느 것도 건드리지 않는다.

## Goals

- `calibrate_gates()`/`calibrate_by_group()["overall"]`(또는 `["groups"][g]`)가 낸 Gate별 `{n, kappa}`를 보고, 표본이 충분하고(`min_samples` 이상) kappa가 기준(`kappa_min`) 이상인지로 "이 Gate를 증거로 신뢰할 수 있는가"를 판정하는 순수 함수를 추가한다.
- 표본이 모자라거나 kappa를 계산할 수 없으면(즉 사람 판정 자체가 없었던 Gate) **신뢰/불신 어느 쪽도 단정하지 않는다**(`trusted: None`) — HAIR-Platform의 `ok: None` 설계와 동일 원칙("판단 보류", 근거 부족을 불신으로 잘못 해석하지 않음).
- 기존 `calibrate_gates`/`calibrate_by_group`의 반환 형식·계산 로직은 한 줄도 바꾸지 않는다(SPEC-022 Goals와 동일 원칙).

## Non-Goals

- `evaluate_gate_scores()`/`HarnessEvaluationGate`/`cli/gate.py`가 이 판정을 자동으로 받아 "불신 Gate는 배포 판정에서 제외"하도록 실제로 연결하는 것 — Context에서 확인했듯 이 레이어는 지금 코어 스코어링과 완전히 분리돼 있고, 이번 스펙은 그 분리를 유지한 채 판정 함수만 추가한다. 실제 배포 판정 연동은 "어느 CLI 플래그로 켤지, 기본값은 어떻게 할지"를 별도로 결정해야 하는 더 큰 변경이라 후속 스펙으로 분리한다(SPEC-022가 골든셋 라벨링 UI를 후속으로 미룬 것과 같은 이유).
- `insights.py`의 `evaluator_trust`(judge 점수 vs 사람 점수, `tasks`에서 매 호출 계산)를 이 Gate 레벨 신뢰 판정으로 대체/확장하는 것 — 둘은 서로 다른 입력(단일 run의 task 목록 vs 여러 run에 걸친 사람 라벨 이력)을 쓰는 별개 개념이라 섞지 않는다. `insights.py`에 새 키(예: `gate_trust`)로 노출하는 것은 이 함수가 먼저 존재해야 설계할 수 있으므로 이 스펙 다음 단계.
- HAIR-Platform의 TTL 캐시(`_trust_cache`, 5분)·SQLite 조회(`_HUMAN_DECIDED` 쿼리)를 SDK로 옮기는 것 — 그건 그 프로젝트의 DB 연동 관심사이지 SDK가 책임질 일이 아니다. SDK는 "이미 계산된 calibration 리포트"만 입력으로 받는다.
- CLI 서브커맨드(`agent-eval gate-trust` 같은) 추가 — Python API로 한정(SPEC-022와 동일한 이유).

## Requirements

- **REQ-1**: `agent_evaluator/gate_calibration.py`에 함수 `gate_trust(report: dict[str, Any], kappa_min: float = 0.6, min_samples: int = 30) -> dict[str, Any]`를 추가.
- **REQ-2**: `report`는 `calibrate_gates()`의 반환 형식(`{"gates": {gate_id: {"n", "kappa", ...}}}`을 가진 dict) — `calibrate_by_group()["overall"]`이나 `["groups"][g]`를 그대로 넘겨도 동작해야 한다(둘 다 `calibrate_gates()`가 낸 같은 형식이므로 별도 분기 불필요, 직접 확인).
- **REQ-3**: Gate 하나(`gid`)의 판정 규칙:
  - `n < min_samples` 이거나 `kappa is None` → `trusted: None`(판단 보류 — "불신"이 아니다).
  - 그 외 → `trusted: kappa >= kappa_min`(bool).
  - `"overall"`과 `"disagreements"`/`"unmeasured"` 등 `gates` 바깥의 다른 최상위 키는 무시(이 함수는 `report["gates"]`만 읽는다).
- **REQ-4**: 반환 형식:
  ```python
  {
      "kappa_min": float, "min_samples": int,
      "gates": {
          gid: {"n": int, "kappa": float | None, "trusted": bool | None}
          for gid in report["gates"]
      },
      "excluded": [gid, ...],   # trusted is False인 Gate id, 정렬된 리스트
      "untested": [gid, ...],   # trusted is None인 Gate id, 정렬된 리스트
      "overall_trusted": (report["gates"]["overall"]에 대한 같은 판정 결과, "overall" 키가 없으면 None),
  }
  ```
- **REQ-5**: `report`가 dict가 아니거나 `"gates"` 키가 없으면/비어 있으면 `ValueError`를 던지지 않고 `{"kappa_min": ..., "min_samples": ..., "gates": {}, "excluded": [], "untested": [], "overall_trusted": None}`을 반환한다(SPEC-022의 "n=0 → {"n": 0}만 반환"과 같은 방어적 설계 — 호출부가 입력을 완전히 통제하지 못하는 오프라인 분석 도구이므로 예외보다 빈 결과가 안전).
- **REQ-6**: `kappa_min`이 `[-1.0, 1.0]` 범위 밖이거나 `min_samples < 1`이면 `ValueError`(사용자 설정 실수를 조용히 통과시키지 않는다 — kappa의 이론적 범위를 벗어난 기준값은 모든 Gate를 영원히 신뢰/불신으로 고정시키는 실수이기 쉽다).

## Interface

```python
from agent_evaluator.gate_calibration import GateLabel, calibrate_by_group, gate_trust

labels = [...]  # 사람이 결재한 과거 run들의 GateLabel 목록 (기존 그대로)
report = calibrate_by_group(labels)

trust = gate_trust(report["overall"], kappa_min=0.6, min_samples=30)
# {
#   "kappa_min": 0.6, "min_samples": 30,
#   "gates": {"A": {"n": 42, "kappa": 0.71, "trusted": True},
#             "G": {"n": 42, "kappa": 0.31, "trusted": False},
#             "F": {"n": 4, "kappa": None, "trusted": None}},
#   "excluded": ["G"], "untested": ["F"], "overall_trusted": True,
# }

# 슬라이스(파이프라인)별로도 그대로:
for group_name, group_report in report["groups"].items():
    print(group_name, gate_trust(group_report, kappa_min=0.6, min_samples=30)["excluded"])
```

## Acceptance

- **REQ-3 (표본 충분 + kappa 통과)**: `n=50, kappa=0.8`인 Gate → `trusted: True`, `excluded`에 없음.
- **REQ-3 (표본 충분 + kappa 미달)**: `n=50, kappa=0.4`인 Gate → `trusted: False`, `excluded`에 포함.
- **REQ-3 (표본 경계값)**: `n=min_samples`(정확히 경계)는 "충분"으로 취급(부등호 `<`이지 `<=`가 아님) — `n=min_samples-1`은 `trusted: None`.
- **REQ-3 (kappa 경계값)**: `kappa == kappa_min`은 `trusted: True`(부등호 `>=`).
- **REQ-3 (kappa None)**: `n`이 충분해도 `kappa: None`(사람 판정이 있어도 pairs가 전부 한쪽으로 쏠려 kappa 공식이 0/0이 되는 경우 등, `_kappa()`가 이미 그런 입력에 `None`을 반환할 수 있음)이면 `trusted: None`.
- **REQ-4**: `excluded`/`untested`가 둘 다 정렬돼 있고 서로 겹치지 않는지(하나의 Gate는 `trusted`가 `True`/`False`/`None` 중 정확히 하나).
- **REQ-4 (overall_trusted)**: `report["gates"]`에 `"overall"` 키가 있으면 그 Gate와 동일한 규칙으로 판정, 없으면 `None`.
- **REQ-5**: `gate_trust({})`, `gate_trust({"gates": {}})`, `gate_trust(None)`(타입 오남용) 모두 예외 없이 빈 결과.
- **REQ-6**: `gate_trust(report, kappa_min=1.5)`/`gate_trust(report, min_samples=0)` 둘 다 `ValueError`.
- **통합 (calibrate_by_group과의 연결)**: `calibrate_gates()`로 만든 실제 리포트(여러 `GateLabel`, 일부 Gate는 일치·일부는 불일치하는 합성 데이터)를 그대로 `gate_trust()`에 넘겨 전체 파이프라인이 끊기지 않는지 확인.

## Compatibility

- `gate_calibration.py`에 함수 하나를 추가할 뿐, 기존 `GateLabel`/`calibrate_gates`/`calibrate_by_group`/`recommend_thresholds`/`_kappa`/`_best_threshold`는 한 줄도 수정하지 않는다(순수 additive, SPEC-022 Compatibility와 동일).
- 새 하드/소프트 의존성 없음(표준 라이브러리만 사용 — 이 모듈은 이미 numpy조차 쓰지 않는다, 직접 확인).

## Rollout

1. `gate_trust()` 구현(REQ-1~6).
2. 단위 테스트 — 경계값(표본 수, kappa 값) 전부(`tests/test_gate_calibration.py`에 추가, 기존 테스트 파일 재사용).
3. `calibrate_gates()`가 만든 실제 리포트를 입력으로 쓰는 통합 테스트 1건.
4. 전체 스위트 통과 확인 후 상태를 Draft → Implemented로 갱신, 이 README의 해당 섹션에 구현 노트 추가, `Docs/specs/README.md` 인덱스 등록.

## Risks

- **"불신"과 "증거 부족"을 혼동할 위험**: `trusted: None`(표본 부족/kappa 미정)을 호출부가 실수로 `False`와 같이 취급하면 "아직 모른다"가 "믿을 수 없다"로 둔갑한다 — Interface 예시와 Acceptance에 두 상태를 명확히 분리해 보여줌으로써 완화하되, 궁극적으로는 소비 코드의 책임이다.
- **kappa의 통계적 불안정성은 SPEC-022 Risks와 동일**: `min_samples` 기본값 30은 HAIR-Platform이 실측(2026-12-17)으로 정착시킨 값을 그대로 가져온 것이지, 통계적으로 유도된 최적값은 아니다 — 더 작은 `min_samples`를 쓰는 호출부는 그만큼 넓은 신뢰구간을 감수해야 한다(이 스펙은 값만 노출하고 경고는 하지 않는다, 범위 밖 SPEC-002).
