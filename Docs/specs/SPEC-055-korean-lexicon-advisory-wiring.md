# SPEC-055: korean_lexicon 자문 결과를 출력 체크 파이프라인에 연결

**Phase:** HAIR-Platform 실사용 리포트 (2026-12-24) · **상태:** Implemented (2026-12-24) · **의존성:** SPEC-047(`korean_lexicon.py`) — 로직 변경 없이 호출부만 신설

## Context

- HAIR-Platform에서 "규정 요약가" 에이전트가 문서 전체에 걸쳐 일관되게 "재택근무"를
  "재근근무"로 오타 낸 사례를 `grounding.term_consistency()`가 잡지 못했다 — 이 함수는 근거
  자료 또는 같은 문서의 다른 위치와 **다른** 단어만 의심 단어로 본다(`grounding.py`의 독스트링:
  "a word one syllable off an **evidence** word"). 오타가 문서 전체에 일관되면 비교 대상 자체가
  없어 원천적으로 탐지 불가 — 이건 고칠 수 있는 버그가 아니라 그 함수의 설계상 한계.
- 정확히 이런 "사전에 없는 한글 단어"를 잡도록 SPEC-047이 `korean_lexicon.py`를 만들었고,
  공개 함수 `lexicon_advisory(text, *, known_vocab=(), evidence=None)`가 이미
  `{"score", "status", "not_measured", "advisory": True, "reason", "words"}` 형태를 리턴한다.
  kiwipiepy 형태소 분석기로 사전에 없는 단어를 찾으므로, evidence/문서 내 비교 없이도 동작한다.
- 그런데 이 모듈은 **고아 상태**였다 — `agent_evaluator/__init__.py`에 export 안 됨, 자기 자신의
  테스트(`tests/test_spec047_korean_lexicon.py`) 말고는 코드베이스 어디에서도 import되지 않았다.
  `findings.py::_examples()`가 이미 `check.get("words")`의 `{"word", "context"}` 모양을 처리하는
  코드를 갖고 있었던 것으로 보아(line 475 부근), 연결까지 계획됐다가 마무리되지 않은 상태로 보인다.

## Goals

- `lexicon_advisory()`를 `task_transforms.check_output()`/`_stored_checks()`에 실제로 연결해,
  host가 받는 `extra["output_signals"]`에 결과가 나타나게 한다.
- `findings.py::output_findings()`에도 연결해, "words가 발견되면" 실제 finding 한 줄로 보이게 한다.
- **어떤 Gate 점수도 바뀌지 않는다** — `korean_lexicon.py` 자신의 독스트링이 명시한 "Never feeds
  a Gate score"를 구조적으로 보장한다(어떤 Gate의 `aggregate.py`도 이 키를 읽지 않음).

## Non-Goals

- `term_consistency()`의 "evidence/문서 내 비교" 설계 자체를 바꾸지 않는다 — 그건 이 SPEC이
  고칠 수 있는 한계가 아니다(일관된 오타를 잡는 건 전적으로 korean_lexicon의 몫으로 남긴다).
- `korean_lexicon.py` 내부 탐지 로직(odd_words/lexicon_advisory)은 한 줄도 바꾸지 않는다 —
  SPEC-047에서 이미 완성·검증된 로직, 이번엔 호출부만 신설.
- `agent_evaluator/__init__.py`의 최상위 export는 바꾸지 않는다 — `grounding.py`(사실상 같은
  성격의 advisory 모듈 그룹)도 최상위에서 export되지 않는 기존 관례와 일치시킨다.

## Requirements

**REQ-1** `check_output()`(`task_transforms.py`)에서 `sensitive_data()` 호출 바로 다음(evidence
유무와 무관하게 — `lexicon_advisory`는 evidence 없이도 동작) `lexicon_advisory()`를 호출해
`found["korean_lexicon"]`에 담는다. `not_measured`면 `None`으로 접어(다른 체크들과 동일 관례).

**REQ-2** `_stored_checks()`에서 `found.get("korean_lexicon")`이 dict면
`out["korean_lexicon_advisory"]`로 그대로 전달 — `figures_check`/`quote_grounding`/
`term_consistency`와 같은 규칙("측정됐으면 pass/warn 상관없이 노출", `sensitive_data`의 "뭔가
발견됐을 때만 노출"과는 다른 규칙 — 이쪽을 따른다).

**REQ-3** `findings.py::_signal_findings()`에서 `signals.get("korean_lexicon")`의 `words`가
있으면 `korean_lexicon_advisory` finding 추가(`terms_suspect`와 동일 패턴, `gate=` 없음 — 어느
Gate에도 안 묶임이 finding 레벨에서도 드러나야 한다).

**REQ-4** `findings.py::_CHECK_TEXT_CODE`/텍스트 테이블에 `korean_lexicon_advisory` 코드 등록
(title/help 문구, en/ko) — host UI가 `check_texts()`로 이 체크의 제목/설명을 가져갈 수 있게.

## Interface

```python
from agent_evaluator.task_transforms import check_output

task = check_output(task, {}, request="분기 실적 검토")
task.extra["output_signals"]["korean_lexicon"]              # {"advisory": True, "words": [...], ...} or None
task.extra["output_signals"]["checks"]["korean_lexicon_advisory"]  # measured일 때만 존재
```

## Acceptance

- 일관된 오타가 담긴(그리고 100+ 한글 글자인) 텍스트를 통과시키면 `korean_lexicon_advisory`가
  `checks`와 `output_findings()` 양쪽에 나타난다.
- 짧은 텍스트/kiwipiepy 미설치 환경에서는 `not_measured`로 안전하게 빠지고(기존 SPEC-047 동작
  그대로), `checks`/findings에 아예 나타나지 않는다(소음 없음).
- Gate A~G 어느 집계 소스 코드에도 `korean_lexicon` 문자열이 등장하지 않는다 — 점수에 영향 줄
  코드 경로 자체가 없음을 구조적으로 보장(두 런의 점수를 비교하는 것보다 강한 보증).

## Compatibility

- 전부 추가뿐(새 키, 새 finding 코드) — 기존 `output_signals`/`checks`/findings 키는 그대로.
- `agent_evaluator/__init__.py` 변경 없음 — 기존 `from agent_evaluator.korean_lexicon import
  lexicon_advisory` 경로를 아는 코드는 계속 그대로 동작.

## Risks

- OOV 탐지는 설치된 kiwipiepy 모델 버전에 의존한다(SPEC-047 문서에 이미 명시된 리스크) — 이번
  SPEC은 그 탐지력 자체를 바꾸지 않았으므로 리스크도 그대로 상속.

## 구현 노트 (2026-12-24)

REQ-1~4 전부 구현. `_stored_checks()`가 `figures_check`/`quote_grounding`/`term_consistency`를
`check_output()`에서 이미 계산한 값과 별개로 **재계산**하는 기존 관례와 달리, korean_lexicon은
`check_output()`이 계산한 `found["korean_lexicon"]`을 그대로 재사용하도록 했다(`sensitive_data`와
동일한 관례) — kiwipiepy 형태소 분석이 비싸서 같은 텍스트를 두 번 분석하지 않기 위함.

**검증**: `tests/test_spec055_korean_lexicon_wiring.py` 신규 6개 전부 통과(그중
`test_no_gate_aggregate_reads_korean_lexicon`은 7개 Gate aggregate 모듈 소스를 직접 읽어
`"korean_lexicon"` 문자열 부재를 확인하는 구조적 테스트). 기존
`test_spec047_korean_lexicon.py`·`test_taskresult_helpers_r69.py`·`test_v130_output_signals.py`·
`test_v131_outcomes_and_report.py`·`test_v140_sensitive_and_output_report.py`·
`test_v150_subject_baseline_record.py` 275개 전부 통과, 회귀 없음.
