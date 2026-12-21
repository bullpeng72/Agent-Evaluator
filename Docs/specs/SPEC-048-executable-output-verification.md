# SPEC-048: 산출물 실행 검증 (코드 테스트 실제 실행 + 브라우저 렌더링 검증)

**Phase:** P10 (실 운영 피드백 — HAIR-Platform 실측) · **상태:** Implemented (2026-12-22) · **의존성:** 신규 opt-in extra `[e2e]`(Playwright) — 이 스펙에서 처음 추가되는 **시스템 바이너리 의존성**(Docker 데몬, 선택적으로 Chromium)

## Context

- 이 스펙도 SPEC-046/047과 같은 출처(HAIR-Platform, 별도 리포)의 실측 데이터에서 나왔고, **세 스펙 중 가장 큰 범위**다. `src/hair_platform/code_tests.py:1-24`(전체 873줄, 2026-11-23 "P0부터 개선 진행해줘" — P0-3)가 직접 확인한 실측:
  - 백엔드 개발 Agent가 "검증 함수 + pytest 테스트"를 만들었는데, 당시 플랫폼의 산출물 검사는 구조·구문(`agent_evaluation.compute_deliverable_runnable()` — "실제 브라우저 실행·기능 테스트는 아니다")까지였다. **사람이 직접 코드를 꺼내 돌려 보고서야 19개 테스트가 통과한다는 걸 확인**했다 — 그 전까지 이 SDK의 Gate A/G는 구문만 맞으면 통과로 채점했다는 뜻.
  - 더 심각한 사례(`agent_evaluation.py:791-794`, 이미 이 SDK 리포에 직접 인용된 적 있는 내용): "구현" 단계 산출물이 완전한 HTML 문서 2개 모두 1천 자 미만 골격(스크립트 없이 자리표시자만)이었는데도 코드 검증·QA·최종 판정을 전부 통과해 '완료'로 끝남.
  - `browser_check.py:1-22`(2026-11-27, 개선 계획 3-3): "구문은 맞아도 열자마자 `TypeError`가 나거나, 아무것도 그려지지 않거나, 버튼을 누르면 오류가 나는 결과물을 사람이 직접 열어 보기 전에는 몰랐다."
- 이 SDK가 지금 제공하는 코드 검증은 **구문 검사뿐**이다 — `grep -rn "compile(\|node --check\|ast\.parse" agent_evaluator/`(직접 확인) 결과 어디에도 생성된 코드나 테스트를 실제로 **실행**하는 경로가 없다. HAIR의 `compute_deliverable_runnable()`와 같은 역할을 하는 기능이 이 SDK 자체에는 존재하지 않는다.
- HAIR 원본의 보안 경계 설계(`code_tests.py:9-13`, 직접 확인) — 이 스펙이 반드시 승계해야 하는 전제:
  - AI가 만든 코드는 웹 검색 결과 등 **외부 입력의 영향을 받을 수 있어 서버에서 그대로 실행하면 안 된다**.
  - Docker가 있으면: `docker run --rm --network=none --cpus=1 --memory=512m --pids-limit=128 -v {work}:/work:ro -w /work python:3.11-slim python /work/_runner.py`(:172-176, 직접 확인 — 네트워크 완전 차단·CPU/메모리/프로세스 수 제한·읽기 전용 마운트).
  - Docker가 없으면: **기본적으로 실행하지 않고 "미평가"로 남긴다**(:103-104) — 관리자가 위험을 알고 `HAIR_ALLOW_LOCAL_CODE_RUN=1`을 명시적으로 설정한 경우에만 임시 디렉터리 + 시간 제한으로 로컬 실행.
  - 컨테이너 이미지에 pytest가 없고 네트워크도 막혀 설치할 수 없어서, **최소 pytest 대체 모듈**(`raises`/`mark.parametrize`/`fixture`/`approx`/`skip`만 지원, :196 이하)을 코드와 함께 컨테이너에 넣어 돌린다 — 대체 모듈이 못 다루는 pytest 기능을 쓴 테스트는 "성공으로 위장하지 않고" 오류로 집계(:17-18).
  - JS/Node도 동일 규칙(`node:22-slim`, Jest 형식 + `node:test` 최소 실행기, :20-24).
- `browser_check.py:1-22`의 보안 경계도 동일 원칙: headless Chromium을 `about:blank`에 직접 주입(파일·서버 주소 아님, 로컬 파일 접근 차단) + 샌드박스 + 전 네트워크 요청 차단, 샌드박스를 못 켜는 환경(루트 컨테이너 등)에서는 기본적으로 실행하지 않음.
- 이 두 모듈(`code_tests.py` 873줄 + `browser_check.py` 259줄, 총 1,132줄)이 HAIR가 SDK 밖에서 직접 구축한 가장 큰 단일 워크어라운드다 — 이 SDK의 구문 검사(`compute_code_syntax_check` 류)로는 "코드가 실제로 동작하는가"를 전혀 알 수 없기 때문.

## Goals

- 산출물에 포함된 테스트(pytest 스타일 Python, Jest/`node:test` 스타일 JavaScript)를 **격리 환경에서 실제로 실행**해 통과/실패 수를 기록하는 opt-in 기능.
- 산출물에 포함된 완전한 HTML 문서를 **headless 브라우저로 열어** 스크립트 런타임 오류·빈 화면·버튼 클릭 오류를 opt-in으로 확인하는 기능.
- HAIR가 실측으로 확정한 보안 경계(네트워크 차단, 자원 제한, 격리 환경 없으면 기본 비활성)를 한 치도 낮추지 않고 그대로 승계.
- 어떤 Gate 점수(A-G) 공식도 바꾸지 않는다 — SPEC-046/047과 동일 원칙, 결과는 `extra`/리포트에 남는 새 신호일 뿐 기존 집계에 자동으로 섞이지 않는다(Non-Goals 참조).

## Non-Goals (이번 스펙에서는 하지 않음)

- **기본 활성화** — Docker/Playwright 둘 다 신규 opt-in extra이고, 코드 실행 자체가 opt-in 플래그 없이는 절대 일어나지 않는다(SPEC-043의 `fault_injection` 같은 기존 opt-in 패턴을 따름).
- **Gate A/G/C 등 기존 공식에 자동 반영** — `output_signals.py`/`gates/*`의 어떤 로직도 수정하지 않는다. 결과는 `task.extra["code_execution"]`/`task.extra["browser_execution"]` 같은 새 키에 담아 두고, Gate 집계에 넣을지는 호출자(host app)가 `gate_ids`에 포함시키는 식으로 직접 결정한다(HAIR 원본이 "단계 `gate_ids`에 넣지 않는 한 통과 판정에는 참여하지 않는다"고 명시한 것과 동일 원칙 — `code_tests.py:108-109`, `browser_check.py:21-22`).
- **로컬(비격리) 실행을 기본값으로 허용** — Docker가 없을 때 로컬로 돌리는 경로 자체는 포팅하되(HAIR가 "admin 신뢰 경계"로 이미 실무에서 쓰는 패턴이므로 Non-Goal이 아님), 기본값은 반드시 "미실행"이고 명시적 opt-in(환경변수나 Config 플래그)이 있어야만 로컬 실행을 허용한다 — 이 경계를 낮추는 건 이번 스펙의 범위가 아니다.
- **최소 pytest/Jest 대체 모듈의 완전한 기능 커버리지** — HAIR 원본처럼 자주 쓰는 기능(`raises`/`parametrize`/`fixture`/`approx`/`skip`, Jest `expect`/`jest.fn`, `node:test`)만 지원하고, 나머지는 "오류"로 집계한다(성공 위장 금지). 전체 pytest/Jest 호환은 범위 밖.
- **CI에서 이 기능 자체를 자동 실행** — 이 SDK 자신의 CI가 Docker-in-CI를 요구하게 만들지 않는다. 테스트는 `docker`가 PATH에 없는 환경에서도 "not_measured 경로"를 검증하는 것으로 충분하고, 실제 컨테이너 실행 경로는 Docker가 있는 로컬/통합 테스트에서만 돈다(`pytest.mark.skipif(shutil.which("docker") is None, ...)`).
- **CLI 서브커맨드** — Python API로 한정(SPEC-022/046/047과 동일한 이유).

## Requirements

- **REQ-1**: 신규 모듈 `agent_evaluator/code_execution.py` — Python/JS 테스트 추출·격리 실행. 인터페이스는 HAIR 원본과 동형(`extract_files`/`has_tests`/`run_tests`/`compute_test_execution`의 동치물)이되 플랫폼 전용 부분(한국어 메시지, HAIR 고유 환경변수 이름)은 제거하고 일반화한다.
- **REQ-2**: 신규 모듈 `agent_evaluator/browser_execution.py` — 완전한 HTML 문서를 Playwright headless Chromium으로 열어 스크립트/콘솔 오류·렌더 여부·버튼 클릭 오류를 확인.
- **REQ-3**: 격리 수준 감지는 `shutil.which("docker")` 유무 + 명시적 opt-in 플래그(환경변수 이름은 HAIR 고유의 `HAIR_ALLOW_LOCAL_CODE_RUN` 대신 `AGENT_EVALUATOR_ALLOW_LOCAL_CODE_EXEC` 같은 SDK 네임스페이스로) — `docker`/`local`/`None`(미실행) 3단계를 그대로 승계.
- **REQ-4**: Docker 실행 커맨드의 보안 플래그(`--network=none --cpus=1 --memory=512m --pids-limit=128`, 읽기 전용 마운트)를 그대로(또는 더 보수적으로) 유지 — 완화하지 않는다.
- **REQ-5 (확정)**: `pyproject.toml`에 새 extra는 **`e2e`(`playwright`) 하나만** 추가한다 — `code_execution.py`는 표준 라이브러리(`subprocess`/`tempfile`/`shutil`)만 쓰고 Docker는 시스템 바이너리(pip로 설치할 대상이 아님)라서, 별도 `sandbox` extra는 실질적인 패키지를 담지 못하는 빈 placeholder가 된다 — 추가하지 않는다.
- **REQ-6**: 결과 반환 형식은 HAIR의 `compute_test_execution()`/`browser_check.compute_browser_execution()`과 동형(`score`/`status`/`not_measured`/`reason`/`languages`) — not_measured일 때 `passed: True`로 두는 HAIR의 관행을 그대로 따른다(Gate가 그 Config를 쓰지 않는 한 "측정 안 된 것을 불통과로 읽지 않는다"는 기존 SDK 전역 규약, `gates/base.py`의 `not_applicable`/`no_data` 상태와 같은 취지). Gate 점수 집계에는 자동으로 섞이지 않는다 — Non-Goals 참조.
- **REQ-7 (확정: HAIR 방식 이식)**: 최소 pytest/Jest 대체 실행기(`_MINI_PYTEST`/`_RUNNER`, HAIR 원본과 동형)를 그대로 이식한다. 기존 `python:3.11-slim`/`node:22-slim` 이미지만 쓰고(이 SDK가 Docker 이미지를 빌드·배포하는 새 책임을 지지 않는다), 대체 모듈이 다루지 못하는 기능을 쓴 테스트는 오류로 집계한다(성공으로 위장하지 않음) — 사용자 확인(2026-12-22)으로 결정.

### 구현 범위 축소 — 브라우저 "게임 조작" 점검은 제외

HAIR 원본은 캔버스가 `requestAnimationFrame`으로 계속 그려지면서 키보드/마우스를 받는 화면(게임류)을
실제로 조작해 보는 별도 점검(`browser_play.py`)을 갖고 있다. 이 스펙은 그 식별 함수(`looks_like_game`)만
이식하고, 실제 조작 로직은 **후속 작업으로 남긴다** — 핵심 가치(페이지가 열리는가, 스크립트 오류 없이
그려지는가, 버튼이 동작하는가)는 이미 커버되고, 게임 조작까지 포함하면 이 세션의 범위가 과도하게 늘어난다는
판단. `browser_execution.compute_browser_execution()`은 게임류 페이지도 일반 페이지와 동일하게(로드 오류·
렌더 여부·버튼 클릭만) 검사한다.

## Interface

```python
from agent_evaluator.code_execution import compute_test_execution
from agent_evaluator.browser_execution import compute_browser_execution

result = compute_test_execution(deliverable_text)
# {"score": 0.95, "status": "pass", "not_measured": False, "isolation": "docker",
#  "total": 19, "passed_count": 18, "languages": {"python": {"total": 19, "passed": 18}},
#  "failures": [...]}
# Docker도 opt-in 로컬 실행도 없으면:
# {"score": None, "status": "not_measured", "not_measured": True,
#  "reason": "No isolated execution environment (Docker) available"}

render = compute_browser_execution(html_text)  # playwright 미설치/샌드박스 불가 시 not_measured
```

## Acceptance

- Docker가 있는 환경: HAIR 실측과 동일한 조건(검증 함수 + pytest 테스트가 담긴 산출물)으로 실제 통과 수가 올바르게 집계되는지.
- Docker가 없는 환경(이 SDK의 일반 CI 조건): opt-in 로컬 실행 플래그가 꺼져 있으면 **코드를 전혀 실행하지 않고** `not_measured`를 반환하는지(보안 경계가 실수로 느슨해지지 않는지가 최우선 확인 대상).
- 대체 pytest/Jest 실행기가 다루지 못하는 기능을 쓴 테스트가 "성공"으로 위장되지 않고 오류로 집계되는지.
- 브라우저 검증: 샌드박스를 켤 수 없는 환경(CI 컨테이너 등)에서 기본적으로 실행하지 않고 `not_measured`인지.

## Compatibility

- 완전히 새로운 모듈 2개 — 기존 `gates/*`/`output_signals.py`/`monitor.py` 어떤 코드 경로도 수정하지 않는다.
- **이 SDK 역사상 처음으로 시스템 바이너리(Docker 데몬, 선택적 Chromium)에 의존하는 기능** — `[otel]`/`[korean]`/`[semantic]` 같은 기존 extra는 전부 pip 패키지였다(Context 참조, 직접 확인 결과 `pyproject.toml` 어디에도 시스템 바이너리를 요구하는 extra가 없음). Docker/Playwright 바이너리 미설치는 ImportError가 아니라 `shutil.which()`/Playwright 자체 설치 확인으로 감지해야 하므로, 기존 "소프트 임포트" 관용구(`try: import X except ImportError`)와 다른 가용성 체크 패턴이 필요하다 — Rollout 전에 이 패턴을 먼저 합의해야 한다.

## Rollout

사용자 확인(2026-12-22) — REQ-7은 HAIR 방식(대체 모듈 이식) 채택, 구현을 같은 세션에서 바로 진행.
이 SDK 자신의 CI는 여전히 Docker를 요구하지 않는다 — `_isolation()`이 Docker 없음을 감지하면
`compute_test_execution`/`run_in_browser`는 (opt-in 로컬 실행 플래그가 없는 한) 아무것도 실행하지 않고
`not_measured`를 반환하므로, 이 리포의 일반 `pytest` 실행에서 Docker 경로는 아예 밟히지 않는다(테스트
스위트는 로컬 opt-in 경로와 실제 Node/Chromium 경로만 검증 — Docker 경로는 로직 동치이고 명령어 구성만
다르므로 별도 모킹 테스트로 커버).

## Risks

- **가장 큰 리스크: 격리가 실수로 느슨해지는 경로**. Docker 유무 감지(`shutil.which`)가 실패하거나 opt-in 플래그 파싱이 잘못되면 "로컬 비격리 실행"이 기본값처럼 동작할 수 있다 — Acceptance의 "Docker 없으면 기본적으로 미실행" 테스트를 가장 먼저, 가장 엄격하게 둬야 한다.
- **Docker 데몬이 없는 환경(이 SDK의 대부분의 사용자·CI)에서는 이 기능 전체가 `not_measured`로만 동작** — 그 자체는 안전하지만, "기능을 추가했는데 대부분 안 쓰인다"는 ROI 리스크가 있다(HAIR는 자체 서버에 Docker를 항상 깔아 둔 특수 조건).
- **Playwright/Chromium은 설치 용량이 크다**(수백 MB) — `[e2e]` extra를 설치한 사용자만 영향받지만, "SDK가 무거워진다"는 인식 리스크가 있어 문서에 명확히 opt-in임을 강조해야 한다.
- **AI가 만든 코드를 실행한다는 것 자체의 책임 소재** — Docker 네트워크 차단·자원 제한을 그대로 승계해도, 이 SDK를 쓰는 누군가가 opt-in 로컬 실행을 자기 책임 하에 켤 수 있다는 사실 자체가 오남용 가능성을 연다. 문서(Interface·경고 메시지)에 "로컬 실행은 AI가 쓴 코드를 신뢰할 때만" 명시해야 한다(HAIR 원본이 "커스텀 Python 도구의 admin 신뢰 경계와 같은 수준"이라고 명시한 것과 동일 수위).

## 구현 노트 (2026-12-22)

- `agent_evaluator/code_execution.py` 신설 — `extract_files`/`has_tests`/`run_tests`(Python)와
  `extract_js_files`/`has_js_tests`/`node_supports_typescript`/`run_js_tests`(JavaScript/TypeScript)
  + 통합 진입점 `compute_test_execution()`. HAIR 원본의 `_MINI_PYTEST`/`_RUNNER`(Python)와
  `_JS_RUNNER`/`_JS_SHIM_JEST`/`_JS_SHIM_NODE`(JS, Jest 형식 + `node:test` 모두 지원)를 그대로
  이식하고 사용자 노출 메시지만 영문화(CLAUDE.md의 런타임 메시지 영문 규칙). `_isolation()`이
  `docker`/`local`/`None` 3단계를 그대로 승계 — Docker 없음 + opt-in 미설정이면 **코드를 한 줄도
  실행하지 않고** `not_measured`를 반환하는 경로를 최우선으로 테스트했다.
- `agent_evaluator/browser_execution.py` 신설 — `find_html_document`/`looks_like_game`/
  `playwright_installed`/`run_in_browser` + 진입점 `compute_browser_execution()`. HAIR의
  `browser_check.py` 러너를 이식(스크립트/콘솔 오류·렌더 여부·버튼 클릭까지); **게임 조작 점검
  (`browser_play.py`)은 Requirements 하단에 적은 대로 이번 범위에서 뺐다** — `looks_like_game()`은
  이식해 두었으니 후속 스펙에서 바로 이어 쓸 수 있다.
- `pyproject.toml`에 `[e2e]` extra(`playwright>=1.40.0,<2.0.0`) 추가 — REQ-5 확정대로 `sandbox`
  extra는 만들지 않았다(코드 실행 자체가 표준 라이브러리만 쓰기 때문).
- 이 개발 환경에는 Docker가 없지만 **Node(v24)와 Playwright+Chromium이 실제로 설치되어 있어서**,
  두 모듈 모두 로컬 opt-in 경로 + 실제 브라우저 경로를 모킹 없이 직접 실행해 검증했다 — Python
  테스트 실행(성공/실패/`raises`/`parametrize`/import 실패), JavaScript 테스트 실행(`describe`/`it`/
  `expect().toBe()` 성공·실패), 브라우저 쪽은 정상 페이지+버튼 클릭 통과, `undefinedFn()` 런타임
  오류 탐지, 빈 화면 탐지까지 전부 실제로 재현해 확인했다. Docker 실행 경로 자체는 커맨드 구성
  로직만 다르고(모킹 테스트로 커버), 이 리포의 일반 `pytest` 실행에서는 전혀 밟히지 않는다.
- 테스트: `tests/test_spec048_code_execution.py` 33건, `tests/test_spec048_browser_execution.py`
  16건 — 총 49건, ruff/mypy 모두 0 new. 전체 스위트 `6024 passed`(SPEC-047 시점 5975 대비 정확히
  +49), 기존 무관 실패 36건(세션 시작 시 `git stash` 베이스라인 대조로 이미 확인된 것과 동일한
  async/MCP 관련 실패 — 회귀 아님) 그대로.
