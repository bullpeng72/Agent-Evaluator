# SPEC-047: 한국어 사전 외 낱말(OOV) 탐지 — 지어낸 낱말 advisory 체크

**Phase:** P10 (실 운영 피드백 — HAIR-Platform 실측) · **상태:** Implemented (2026-12-22) · **의존성:** `kiwipiepy`(이미 존재하는 `[korean]` extra, 새 의존성 추가 없음)

> **구현 노트 (2026-12-22)**: `agent_evaluator/korean_lexicon.py` 신설 — `available`/`odd_words`/`lexicon_advisory`(REQ-2~4) + `_known`/`_decomposable`/`_strip_endings`/`_word_ok`/`_vocab_from`(REQ-5, HAIR 원본 알고리즘 그대로 이식) 전부 구현. `core/trackers/layer1.py::_try_load_kiwi()`의 경고 메시지를 호출자 중립적으로 1줄 일반화(기존 동작 불변, assert하는 테스트 0건 확인 후 진행). `tests/test_spec047_korean_lexicon.py`(19건, kiwipiepy 미설치 환경은 자동 skip)로 검증. **이 세션에서 kiwipiepy 0.24.0으로 직접 실행해 발견한 사실**: HAIR가 보고한 3개 실측 사례 중 "이모니즘"은 그대로 재현되지만 "분인 처리"·"순현나름"은 이 analyzer 버전의 통계적 문맥 분해가 달라 OOV로 잡히지 않음(알고리즘 포팅 결함이 아니라 모델 버전 차이 — Risks에 명시) → Acceptance를 실제로 검증 가능한 범위로 수정(REQ-3)하고 독립적인 무의미 낱말("퍼들럭") 사례를 추가해 메커니즘 자체의 정확성은 모델-버전-불문으로 확인. ruff/mypy 0 new, 전체 스위트 5975 passed(SPEC-046 대비 +19, 회귀 0, 기존 36건 무관 실패는 동일).

## Context

- 이 스펙도 SPEC-046과 같은 출처(HAIR-Platform, 별도 리포)의 실측 데이터에서 나왔다. `src/hair_platform/korean_lexicon.py:1-23`(2026-11-25, 사용자 요청 "한국어 사전 기반으로 이상한 낱말 탐지")가 직접 확인한 실측:
  - 계약서·영업 파이프라인 결과물에서 로컬 35B 모델이 "이모니즘", "분인 처리", "순현나름"처럼 한국어 글자로만 된 **뜻 없는 낱말**을 지어냄 — 환각이지만 사실관계 오류가 아니라 "그런 낱말 자체가 없다"는 종류라, 기존 사실 검증(근거 대조)으로는 못 잡는다.
  - 형태소 분석기 kiwipiepy의 OOV(사전에 없는 형태소) 탐지로 실측: 지어낸 낱말 3/3 검출, 결과물 8건에서 오탐 2건, 정상 문서 오탐률 1,000자당 0.12~0.20건.
  - 한계(명시): 다른 실제 낱말로 바뀐 오타("발표 노트"→"발포 노트")는 사전에 있는 낱말이라 못 잡는다(그건 이미 이 SDK의 `agent_evaluator.grounding.term_consistency`가 근거 대조로 일부 잡음, SPEC 이전 작업으로 이미 이식 완료 — 직접 확인, `grounding.py:13`). 이 스펙은 그 틈의 **반대편**(실존 낱말로 안 바뀐, 아예 없는 낱말)을 메운다.
- 이 SDK에는 이미 한국어 형태소 분석(kiwipiepy) 연동이 있다 — `agent_evaluator/core/trackers/layer1.py:307-328`의 `_try_load_kiwi()`: 프로세스 전체에서 `Kiwi()` 인스턴스 하나를 공유(v1.4.1, "인스턴스 생성 ~0.6초 + 중복 생성 시 46회·10배 느려짐" 실측 주석). `pyproject.toml:113-116`에 이미 `korean = ["kiwipiepy>=0.17.0"]` extra가 존재(`use_korean_tokenizer=True`로 `AccuracyEvaluator`/`HallucinationDetector`가 소비) — **새 하드/소프트 의존성이 필요 없다**, 이미 있는 선택 설치를 재사용한다.
- `grounding.py`(SPEC-022류 선례, 이미 이 SDK에 존재 — docstring이 "Ported from a production Korean human/AI work platform"라고 직접 명시)가 이미 같은 출처(HAIR-Platform)의 수치·인용·용어 검사를 **의존성 없이** 이식한 선례다 — 이번 스펙은 같은 출처의 "지어낸 낱말" 검사를 이식하되, 이건 형태소 분석이 필수라 완전 무의존 이식이 불가능하다(`grounding.py`와 달리 `[korean]` extra가 필요 — Non-Goals/Compatibility에 명시).
- HAIR 쪽 원본(`korean_lexicon.py` 전체 350줄, 직접 확인)의 책임 분리를 그대로 따른다:
  - **이식 대상(결정론적 탐지)**: `_known`/`_decomposable`/`_strip_endings`/`_word_ok`(:124-157, 합성어 분해·조사 제거 로직) + `_vocab_from`/`odd_words`(:206-214, 243-280, 반복 3회 이상은 의도된 용어로 간주·OOV 형태소가 포함된 어절이 호출자 제공 어휘에 있으면 정상 처리) + `gate_score`류 advisory 래퍼(:283-302).
  - **이식 대상이 아님(플랫폼 전용)**: `_platform_corpus()`(:160-190, 그 프로젝트의 화면 문구·스킬 지침·시드 데이터를 직접 import) — SDK는 어떤 호스트 앱의 내부 모듈도 알지 못하므로, 그 자리를 호출자가 넘기는 `known_vocab: Iterable[str]` 파라미터로 대체한다(Goals 참조). `repair_words()`(:317-350, LLM 호출로 교정) — SDK의 기존 원칙(`grounding.py`의 수치 검사도 "교정은 호스트 책임"으로 LLM 호출을 이식하지 않았다, 직접 확인 `numeric_check.py:27-29`)을 그대로 따라 **탐지만** 이식하고 교정은 Non-Goals로 둔다. 디스크 캐시(`_cache_path`/`~/.cache/hair-platform/`)·서버 기동 시 미리 빌드(`warm_up_in_background`)도 호스트 앱의 운영 관심사라 이식하지 않는다(호출자가 원하면 `known_vocab`을 자신이 캐싱해서 넘기면 된다).

## Goals

- 한국어 본문에서 사전에 없는(OOV) 낱말 — 합성어 분해·조사 제거로도 설명되지 않고, 호출자가 넘긴 어휘(근거 자료·도메인 용어집)에도 없고, 같은 글에서 반복되지도 않는 — 을 결정론적으로 찾아낸다.
- `kiwipiepy`가 없거나(soft-import), 분석할 한국어 글자 수가 너무 적으면(문맥 부족으로 오탐만 늘어남) **단정하지 않고 `None`/`not_measured`**를 반환한다 — HAIR 원본의 "참고용(advisory), 통과 판정에 넣지 않는다" 원칙을 그대로 유지(Non-Goals 참조).
- 기존 `_try_load_kiwi()`의 프로세스 공유 싱글턴을 그대로 재사용해, 이 체크를 켜도 `Kiwi()` 인스턴스가 추가로 생기지 않는다(메모리·초기화 시간 중복 방지 — Context의 "46회 중복 생성 10배 느려짐" 교훈을 반복하지 않음).

## Non-Goals

- LLM 호출을 통한 교정(HAIR의 `repair_words()`) — 탐지만 한다. 교정이 필요한 호출자는 이 함수가 낸 `words`(걸린 낱말 + 문맥) 목록을 자신의 LLM 호출로 넘기면 된다(`grounding.py`의 수치 검사가 교정을 호스트에 맡긴 것과 동일 패턴).
- 어떤 Gate 점수(A-G) 계산에도 연결하지 않는다 — HAIR 원본이 명시한 "advisory, 통과 판정·인박스 경고에는 넣지 않는다" 원칙을 그대로 유지한다. `insights.py`에 새 키로 노출하거나 `output_signals`에 연결하는 것은 이 함수가 먼저 안정화된 뒤에 검토할 후속 스펙.
- 어휘 소스(디스크 캐시, 서버 기동 시 사전 빌드, 특정 호스트 앱의 코드·화면 문구에서 어휘 추출)를 SDK가 대신 만들어 주는 것 — `known_vocab: Iterable[str]`을 받는 순수 함수로 그친다. 캐싱·사전 빌드는 호출자 책임(Context 참조).
- CLI 서브커맨드 추가 — Python API로 한정(SPEC-022/046과 동일한 이유).
- 외국어로 바뀐 오타·실존 낱말로 바뀐 오타 탐지 — 그건 이미 이식된 `grounding.term_consistency`의 몫(Context 참조), 이 스펙과 중복하지 않는다.

## Requirements

- **REQ-1**: 신규 모듈 `agent_evaluator/korean_lexicon.py`.
- **REQ-2**: `available() -> bool` — `agent_evaluator.core.trackers.layer1._try_load_kiwi()`가 `None`이 아닌 인스턴스를 반환하면 `True`(소프트 임포트, kiwipiepy 미설치 시 경고 로그 1회 후 `False` — 기존 `_try_load_kiwi()`의 로그 동작을 그대로 상속).
- **REQ-3**: `odd_words(text: str, *, known_vocab: Iterable[str] = (), evidence: str | None = None, min_hangul_chars: int = 100, max_words: int = 10) -> list[dict] | None`:
  - 본문의 한글 글자 수 합이 `min_hangul_chars` 미만이거나 `available()`이 `False`면 `None`(미평가 — "검사 안 함"과 "문제 없음"을 구분).
  - 그 외엔 `[{"word": str, "context": str}, ...]`(최대 `max_words`개) — HAIR 원본 `odd_words()`(:243-280)와 동일한 판정 순서: ①같은 글에서 3회 이상 나온 낱말은 의도한 용어로 제외, ②`known_vocab`에 있거나 사전 낱말이거나 합성어로 분해되면 제외(`_known`/`_decomposable`), ③조사·어미를 뗀 줄기(2음절 이상)가 ②를 만족해도 제외, ④그 형태소가 포함된 어절(또는 조사를 뗀 어절)이 `known_vocab`이나 `evidence`에서 뽑은 어휘에 있으면 제외.
  - `context`는 해당 어절 앞뒤 15자(개행은 공백으로).
- **REQ-4**: `lexicon_advisory(text: str, *, known_vocab: Iterable[str] = (), evidence: str | None = None) -> dict` — HAIR `gate_score()`(:283-302)와 동일한 반환 형식:
  ```python
  {"score": float | None, "status": "pass" | "warn" | "not_measured",
   "not_measured": bool, "advisory": True, "reason": str | None, "words": list[dict]}
  ```
  `score = round(max(0.0, 1 - 0.2 * len(words)), 3)`(걸린 낱말마다 0.2 감점, 5개 이상이면 0) — `words`가 비면 `"pass"`, 있으면 `"warn"`, `odd_words()`가 `None`이면 `"not_measured"`(이유를 `reason`에, 예: `"kiwipiepy not installed"` / `"Korean text too short to check"`).
- **REQ-5**: 합성어 분해(`_decomposable`)·조사/어미 제거(`_strip_endings`)·사전 낱말 판정(`_known`)은 HAIR 원본의 상수(`_PREFIX`/`_SUFFIX`/`_ENDINGS`, :41-50)와 알고리즘을 그대로 이식한다(재현성 확인된 로직을 바꿀 이유가 없음) — `functools.lru_cache`도 그대로 유지(반복 호출 성능).
- **REQ-6**: 새 하드/소프트 의존성 없음 — `kiwipiepy`는 이미 있는 `[korean]` extra 그대로 재사용, `pyproject.toml` 수정 없음.

## Interface

```python
from agent_evaluator.korean_lexicon import available, lexicon_advisory, odd_words

# known_vocab — 호출자의 도메인 용어집(예: 조직 고유명사, 자주 쓰는 외래어). 안 주면 빈 어휘로 검사.
domain_terms = ["빌더", "웹훅", "임베딩", "하니스"]

result = lexicon_advisory(response_text, known_vocab=domain_terms, evidence=source_document)
# {"score": 0.8, "status": "warn", "not_measured": False, "advisory": True, "reason": None,
#  "words": [{"word": "순현나름", "context": "...작년 대비 순현나름이 개선되어..."}]}

if result["words"]:
    attach_to_report(result)  # Gate 판정에는 안 넣고 참고 배지로만 표시 — 호출자 책임
```

## Acceptance

- **REQ-2**: kiwipiepy가 설치된 테스트 환경에서 `available() is True`; `monkeypatch`로 `_try_load_kiwi`가 `None`을 반환하게 하면 `available() is False`.
- **REQ-3 (지어낸 낱말 검출)**: HAIR 실측 사례 중 "이모니즘"을 포함한 100자 이상 한국어 문단을 넣어 `odd_words()`에 검출되는지(회귀 테스트로 실측 재현) + 임의로 지어낸 무의미 낱말("퍼들럭" 등) 하나로 독립 사례 1건 더. **구현 중 직접 확인(이 세션, kiwipiepy 0.24.0)**: HAIR의 나머지 두 사례("분인 처리"·"순현나름")는 이 analyzer 버전/모델에서는 문장 안에서 OOV로 표시되지 않았다(형태소 분석기가 통계 모델이라 버전마다 문맥 분해가 달라짐 — "순현"이 고립된 낱말로는 OOV, 문장 맥락에서는 "순"+"현"으로 분해돼 사전 낱말 취급됨; "분인"은 "분"+"이"+"ᆫ"으로 분해돼 애초에 OOV 토큰이 없음). 알고리즘 자체(합성어 분해·조사 제거·반복 억제)는 HAIR 원본과 동일하게 이식했고 이 차이는 **analyzer 모델의 특성**이지 이식 버그가 아니므로, Acceptance는 이 세션에서 실제로 재현되는 사례로 한정한다(Risks에 명시).
- **REQ-3 (오탐 억제 — 합성어)**: "지식재산"(지식+재산, 둘 다 사전 낱말 2음절 이상)처럼 분해되는 합성어는 검출되지 않음. "분인"(분+인, 두 조각 모두 1음절)은 합성어로 보지 않아 검출됨(HAIR 원본이 명시한 경계 사례).
- **REQ-3 (오탐 억제 — 조사 제거)**: "카드의"(카드+의)처럼 조사를 떼면 사전 낱말인 경우 검출되지 않음.
- **REQ-3 (오탐 억제 — known_vocab)**: `known_vocab=["빌더"]`를 주면 "빌더" 포함 문장이 검출되지 않되, 안 주면 검출됨(kiwipiepy 사전 기준 OOV이므로).
- **REQ-3 (오탐 억제 — evidence)**: `known_vocab` 없이도 `evidence`에 같은 낱말이 있으면 검출되지 않음.
- **REQ-3 (반복 억제)**: 같은 OOV 낱말이 한 글에 3회 이상 나오면 검출되지 않음(2회는 검출).
- **REQ-3 (미평가 — 짧은 글)**: 한글 글자 수 합 < `min_hangul_chars`인 입력 → `odd_words() is None`.
- **REQ-3 (미평가 — kiwipiepy 없음)**: `available()`을 `False`로 monkeypatch → `odd_words() is None`(텍스트 길이와 무관).
- **REQ-4**: `words=[]` → `status="pass", score=1.0`; `words` 1개 → `score=0.8`; 5개 이상 → `score=0.0`; `odd_words() is None`인 두 경우 각각 `status="not_measured", score=None`이고 `reason`이 구분됨.
- **REQ-6**: `pyproject.toml` diff 없음(git diff로 확인) — 기존 `[korean]` extra 설치만으로 전체 테스트가 통과.

## Compatibility

- 완전히 새로운 모듈 — 기존 `gates/*`/`monitor.py`/`grounding.py`/`language_packs.py`의 어떤 코드 경로도 수정하지 않는다(순수 additive).
- `core/trackers/layer1.py::_try_load_kiwi()`를 그대로 재사용(새 함수를 복제하지 않음) — 이 함수의 경고 로그 문구를 "use_korean_tokenizer=True but …"(단일 호출자 가정)에서 "kiwipiepy is not installed …"(호출자 중립)로 일반화하는 1줄 수정이 선행되어야 한다(기존 동작은 동일, 로그 텍스트만 변경 — 이 텍스트를 assert하는 테스트 없음을 확인함, `grep -rn` 결과 0건).
- `kiwipiepy`는 이미 있는 `[korean]` extra 그대로 — 새 extra 신설 없음.

## Rollout

1. `core/trackers/layer1.py`의 `_try_load_kiwi()` 경고 메시지 일반화(1줄).
2. `agent_evaluator/korean_lexicon.py` 신설 — `_known`/`_decomposable`/`_strip_endings`/`_word_ok`/`_vocab_from`(REQ-5) 이식, `available`/`odd_words`/`lexicon_advisory`(REQ-2~4) 구현.
3. 단위 테스트 — HAIR 실측 3사례 회귀, 오탐 억제 경계 사례 전부, kiwipiepy 유무 양쪽 경로.
4. 전체 스위트 통과 확인 후 상태를 Draft → Implemented로 갱신, `Docs/specs/README.md` 인덱스 등록.

## Risks

- **오탐률(과 검출률)은 HAIR의 특정 코퍼스(계약서·영업 보고서, 로컬 35B 모델)·kiwipiepy 모델 버전 기준 실측치**라 다른 도메인/모델/analyzer 버전에서는 다를 수 있다 — 이 세션에서 설치된 kiwipiepy 0.24.0으로 직접 확인한 결과, HAIR가 보고한 3사례 중 "이모니즘"만 재현되고 나머지 둘은 이 버전의 통계 모델이 다르게 분해해 OOV로 안 잡혔다(REQ-3 Acceptance 참조). 이 스펙은 알고리즘을 충실히 이식할 뿐 특정 analyzer 버전의 검출률·오탐률 자체를 보증하지 않는다(advisory로 설계된 이유이기도 하다) — kiwipiepy 버전이 바뀌면 검출되는 낱말 집합도 바뀔 수 있음을 호출자가 알아야 한다.
- **`known_vocab`을 안 주는 호출자는 HAIR가 실측한 것보다 오탐이 많을 수 있다** — HAIR 원본은 `known_vocab`에 해당하는 자리(`_platform_vocab()`)를 플랫폼 전체 문구·스킬 지침으로 채워 오탐을 크게 줄였다(Context 참조). 이 스펙은 그 어휘 구축을 호스트 책임으로 넘기므로, 호출자가 빈 `known_vocab`으로 쓰면 그 억제 효과가 없다 — 문서(Interface 예시)에 명시해 완화한다.
- **`functools.lru_cache`를 쓰는 `_known`/`_decomposable`가 프로세스 생애 동안 무한히 커질 수 있다**(HAIR 원본과 동일한 설계, `maxsize=50_000`로 상한은 있음) — 이 스펙은 원본 그대로 이식하므로 같은 한도를 유지한다.
