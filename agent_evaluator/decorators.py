"""
@agent_eval / @batch_eval / @conversation_eval / eval_context
=============================================================
Opik ``@track`` 스타일로 agent-evaluator를 적용할 수 있는 데코레이터 모음.

데코레이터 목록
---------------
``agent_eval``
    동기·비동기 에이전트 함수에 Layer 1+2 평가를 자동 적용.
    retry(``max_retries``), 프레임워크 어댑터(``framework``), async 자동 감지 내장.
``batch_eval``
    List 입력 → List 처리 배치 함수용 (실행 모델이 다름, 별도 유지).
``conversation_eval``
    멀티턴 대화 함수에 ``ConversationSession`` 기반 세션 평가를 자동 적용.

추가 유틸
---------
``EvalMetadata``
    함수가 ``(response, EvalMetadata(...))`` 튜플을 반환할 때 사용하는 메타데이터
    컨테이너. 데코레이터가 자동 계산할 수 없는 필드를 함수 내부에서 주입한다.
``get_eval_ctx``
    함수 본문에서 현재 평가 컨텍스트(스레드 로컬)에 접근해 메타데이터를 동적으로
    주입한다.  반환값 타입을 바꾸고 싶지 않을 때 ``EvalMetadata`` 튜플 대신 사용.
``flush_conversation``
    ``conversation_eval`` 세션을 명시적으로 종료하고 지표를 기록한다.

파라미터 탐지 우선순위
----------------------
1. ``question_arg`` 에 지정한 이름의 파라미터
2. 함수의 첫 번째 positional 인자
3. 빈 문자열

메타데이터 병합 우선순위 (높은 순)
-------------------------------------
``EvalMetadata`` 튜플 반환  >  ``get_eval_ctx()`` 스레드 로컬  >  데코레이터 파라미터  >  자동 계산

반환값 변환 규칙
-----------------
- OpenAI ``ChatCompletion`` → ``choices[0].message.content``
- Anthropic ``Message`` → ``content[0].text`` + 토큰 자동 추출 (input + output)
- Google Gemini ``GenerateContentResponse`` → ``candidates[0].content.parts[0].text`` + 토큰 자동 추출 (prompt + candidates)
- LangChain ``BaseMessage`` (``content`` 속성) → ``.content``
- ``dict`` → ``"answer"`` / ``"output"`` / ``"result"`` / ``"text"`` 순으로 탐색
- 그 외 → ``str(raw)``

스트리밍 generator 함수(sync ``yield`` / async ``async for``)도 chunk passthrough 방식으로 지원

비동기 안전성
--------------
``get_eval_ctx()`` 는 ``contextvars.ContextVar`` 기반으로 구현되어 있어
``asyncio.create_task()`` / ``asyncio.gather()`` 등 동시 코루틴 환경에서도
각 태스크가 독립된 컨텍스트를 가진다. (threading.local 의 충돌 문제 없음)
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import dataclasses
import functools
import inspect
import logging
import random
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Literal, Union, cast

if TYPE_CHECKING:
    from agent_evaluator import PerformanceMonitor, TaskResult

# M1: 프레임워크 식별자 Literal — IDE 자동완성 지원 (Python 3.8+ 지원, from __future__ import annotations)
FrameworkLiteral = Literal[
    "native", "langchain", "langgraph", "crewai", "autogen",
    "dspy", "pydanticai", "anthropic", "openai", "gemini", "vertexai",
    "llamaindex", "haystack", "cohere", "groq", "mistral",
    "bedrock", "smolagents", "semantic_kernel", "ollama", "vllm", "huggingface",
    "openai_agents", "google_adk", "claude_agent_sdk",
]

logger = logging.getLogger(__name__)

__all__ = [
    "agent_eval",
    "agent_eval_async",
    "agent_eval_with_retry",
    "batch_eval",
    "conversation_eval",
    "flush_conversation",
    "flush_all_conversations",  # Gap S
    "eval_context",
    "EvalDecorator",   # Gap N
    "EvalMetadata",
    "TurnMetadata",
    "get_eval_ctx",
    # Task 1: 프레임워크 어댑터
    "_FRAMEWORK_ADAPTERS",
    "_extract_langchain_metadata",
    "_extract_langgraph_metadata",
    "_extract_crewai_metadata",
    "_extract_autogen_metadata",
    "_extract_dspy_metadata",
    "_extract_pydanticai_metadata",
    "_extract_anthropic_metadata",
    "_extract_openai_metadata",
    "_extract_gemini_metadata",
    "_extract_llamaindex_metadata",
    "_extract_haystack_metadata",
    # C6: 어댑터 메타데이터 레지스트리
    "_FRAMEWORK_ADAPTER_META",
    "get_framework_info",
    # Task 4: TaskType 정규화
    "_normalize_task_type",
    # Task 5: SimpleTaskAlertRule
    "SimpleTaskAlertRule",
    # M1: 프레임워크 타입 힌트
    "FrameworkLiteral",
    # H1-H4
    "AGENT_EVAL_PRESETS",
    # 항목 W: preset 런타임 등록
    "register_preset",
    # v0.8.1+: 파라미터 묶음 데이터클래스
    "RetryConfig",
    "LLMJudgeConfig",
    "SecurityConfig",
]


# ---------------------------------------------------------------------------
# RetryConfig — 재시도 파라미터 묶음 (v0.8.1+)
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class RetryConfig:
    """agent_eval / batch_eval / conversation_eval 재시도 설정.

    Example::

        @agent_eval(monitor, task_type="qa", retry=RetryConfig(max=3, delay=1.0, backoff=2.0))
        def agent(question, ground_truth=""): ...
    """
    max: int = 1
    on: tuple = dataclasses.field(default_factory=lambda: (Exception,))
    delay: float = 0.0
    backoff: float = 1.0
    jitter_type: str = "full"
    max_delay: float = 60.0
    should_retry: Callable | None = None
    on_retry: Callable | None = None


# ---------------------------------------------------------------------------
# LLMJudgeConfig — LLM-as-Judge 설정 묶음 (v0.8.2+)
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class LLMJudgeConfig:
    """LLM-as-Judge 설정 묶음.

    Example::

        @agent_eval(monitor, llm_judge=LLMJudgeConfig(model="claude-haiku-4-5-20251001", criteria=["accuracy"]))
        def agent(question, ground_truth=""): ...
    """
    model: str | None = None
    criteria: list[str] | None = None
    sample_rate: float = 0.1
    escalation_model: str | None = None
    escalation_threshold: float = 2.5
    budget_per_day: float | None = None
    budget_storage_path: str | None = None
    max_context_chars: int = 4000
    seed: int | None = None
    # v1.2 — judge transport: a local / self-hosted model or the host's own gateway.
    #   provider: "anthropic" | "openai" | "ollama" | "openai_compatible" | "custom"
    #   call_fn(system_prompt, user_message, model) -> text (or {"text", "input_tokens", ...})
    provider: str | None = None
    base_url: str | None = None
    call_fn: Callable[[str, str, str], Any] | None = None
    request_timeout: float | None = None
    think: bool | None = False

    def transport(self) -> dict[str, Any]:
        """The LLMJudge keyword arguments for the transport fields that were set."""
        out: dict[str, Any] = {
            k: getattr(self, k) for k in ("provider", "base_url", "call_fn", "request_timeout")
            if getattr(self, k) is not None
        }
        if out:
            out["think"] = self.think
        return out


# ---------------------------------------------------------------------------
# SecurityConfig — 보안 메트릭 설정 묶음 (v0.8.3+)
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class SecurityConfig:
    """보안 메트릭 설정 묶음.

    Example::

        @agent_eval(monitor, task_type="tool_use",
                    security=SecurityConfig(allowed_tools=["search"], restricted_tools=["shell_exec"],
                                            sample_rate=0.2))
        def agent(question, ground_truth=""): ...
    """
    allowed_tools: list[str] | None = None
    restricted_tools: list[str] | None = None
    sample_rate: float = 1.0  # InputSanitizationTracker·OutputLeakageDetector 샘플링 비율 (0.0–1.0)


# ---------------------------------------------------------------------------
# v0.9.0+: Phase 1 Harness Config 데이터클래스 6개 (A/B/C/G 그룹 보조)
# ---------------------------------------------------------------------------


# SPEC-000: Gate A 패키지로 이관됨 — 원본 구현은 gates/gate_a_goal/configs.py 참조
from .gates.gate_a_goal.configs import (
    ContextRetentionConfig,  # noqa: F401,E402
    GoalAlignmentConfig,  # noqa: F401,E402
    InstructionConfig,  # noqa: F401,E402
    KnowledgeRetentionConfig,  # noqa: F401,E402
    PlanConfig,  # noqa: F401,E402
    SubtaskConfig,  # noqa: F401,E402
)

# ---------------------------------------------------------------------------
# v0.9.2+: Phase 3 Harness Config 데이터클래스
# ---------------------------------------------------------------------------
# SPEC-000: Gate B 패키지로 이관됨 — 원본 구현은 gates/gate_b_behavioral/configs.py 참조
from .gates.gate_b_behavioral.configs import (
    ContextWindowConfig,  # noqa: F401,E402
    DeadlockConfig,  # noqa: F401,E402
    LoopDetectionConfig,  # noqa: F401,E402
    ScopeConfig,  # noqa: F401,E402
    StateConsistencyConfig,  # noqa: F401,E402
    ToolParameterSafetyConfig,  # noqa: F401,E402
)

# v0.9.3+: Phase 6 Harness Config 데이터클래스
# SPEC-000: Gate C 패키지로 이관됨 — 원본 구현은 gates/gate_c_reliability/configs.py 참조
from .gates.gate_c_reliability.configs import (
    FaultToleranceConfig,  # noqa: F401,E402
    GracefulDegradationConfig,  # noqa: F401,E402
    IdempotencyConfig,  # noqa: F401,E402
    ReproducibilityConfig,  # noqa: F401,E402
    RetryConsistencyConfig,  # noqa: F401,E402
)

# ---------------------------------------------------------------------------
# v0.9.1+: 신규 Harness Config 데이터클래스 7개
# ---------------------------------------------------------------------------
# SPEC-000: Gate D 패키지로 이관됨 — 원본 구현은 gates/gate_d_performance/configs.py 참조
from .gates.gate_d_performance.configs import (
    CostPredictabilityConfig,  # noqa: F401,E402
    EfficiencyConfig,  # noqa: F401,E402
    ResourceBudgetConfig,  # noqa: F401,E402
    SLAConfig,  # noqa: F401,E402
    TTFTVariabilityConfig,  # noqa: F401,E402
)

# SPEC-000: Gate E 패키지로 이관됨 — 원본 구현은 gates/gate_e_security/configs.py 참조
from .gates.gate_e_security.configs import (
    ComplianceConfig,  # noqa: F401,E402
    ThreatResponseConfig,  # noqa: F401,E402
    ThreatSeverityConfig,  # noqa: F401,E402
)

# v0.9.3+: Phase 4 Harness Config 데이터클래스
# SPEC-000 Commit 1: Gate F 패키지로 이관됨 — 원본 구현은 gates/gate_f_multiagent/configs.py 참조
from .gates.gate_f_multiagent.configs import (
    AgentRoleConfig,  # noqa: F401,E402
    ConflictResolutionConfig,  # noqa: F401,E402
    ConsensusConfig,  # noqa: F401,E402
    PropagationConfig,  # noqa: F401,E402
)

# SPEC-000: Gate G 패키지로 이관됨 — 원본 구현은 gates/gate_g_observability/configs.py 참조
from .gates.gate_g_observability.configs import (
    ErrorDiagnosisConfig,  # noqa: F401,E402
    ExplainabilityConfig,  # noqa: F401,E402
    LatencyAttributionConfig,  # noqa: F401,E402
    ObservabilityConfig,  # noqa: F401,E402
)

# PEP 484 명시적 재노출 — 위 33개 Harness Config는 gates/gate_x/configs.py가 원본 정의처이고
# 여기서는 재노출만 하지만(__all__ 정의 시점엔 아직 import되지 않아 위 목록에 못 실림),
# `from agent_evaluator.decorators import InstructionConfig, ...`가 문서화된 공개 API이므로
# __all__에 추가해 정적 분석기가 "private import"로 오판하지 않도록 한다.
__all__.extend([
    # Gate A
    "ContextRetentionConfig", "GoalAlignmentConfig", "InstructionConfig",
    "KnowledgeRetentionConfig", "PlanConfig", "SubtaskConfig",
    # Gate B
    "ContextWindowConfig", "DeadlockConfig", "LoopDetectionConfig",
    "ScopeConfig", "StateConsistencyConfig", "ToolParameterSafetyConfig",
    # Gate C
    "FaultToleranceConfig", "GracefulDegradationConfig", "IdempotencyConfig",
    "ReproducibilityConfig", "RetryConsistencyConfig",
    # Gate D
    "CostPredictabilityConfig", "EfficiencyConfig", "ResourceBudgetConfig",
    "SLAConfig", "TTFTVariabilityConfig",
    # Gate E
    "ComplianceConfig", "ThreatResponseConfig", "ThreatSeverityConfig",
    # Gate F
    "AgentRoleConfig", "ConflictResolutionConfig", "ConsensusConfig", "PropagationConfig",
    # Gate G
    "ErrorDiagnosisConfig", "ExplainabilityConfig", "LatencyAttributionConfig", "ObservabilityConfig",
])

# ---------------------------------------------------------------------------
# EvalMetadata / TurnMetadata + raw-response readers  ->  _eval_shared.py
# Extracted to keep this module navigable. Re-exported here unchanged:
# `from agent_evaluator.decorators import EvalMetadata` stays the documented path.
# ---------------------------------------------------------------------------

from agent_evaluator._eval_shared import (  # noqa: E402, I001
    EvalMetadata as EvalMetadata,
    TurnMetadata as TurnMetadata,
    _extract_anthropic_tokens as _extract_anthropic_tokens,
    _extract_cohere_tokens as _extract_cohere_tokens,
    _extract_gemini_tokens as _extract_gemini_tokens,
    _extract_response as _extract_response,
    _is_anthropic_response as _is_anthropic_response,
    _is_cohere_response as _is_cohere_response,
    _is_gemini_response as _is_gemini_response,
    _is_langchain_response as _is_langchain_response,
    _is_openai_response as _is_openai_response,
    _normalize_task_type as _normalize_task_type,
    _split_raw as _split_raw,
    _split_turn_raw as _split_turn_raw,
)


# ---------------------------------------------------------------------------
# ContextVar eval_context — 반환값 타입 변경 없이 메타데이터 주입
# ---------------------------------------------------------------------------

@dataclass
class _EvalContext:
    """스레드 로컬 평가 컨텍스트. ``get_eval_ctx()`` 로 접근.

    ``EvalMetadata`` 와 동일한 필드를 가지나, 반환값 타입을 바꾸고 싶지 않을 때
    함수 본문에서 직접 속성을 수정하는 방식으로 사용한다.

    Example::

        @agent_eval(monitor, task_type="tool_use")
        def my_agent(question, ground_truth=""):
            result = executor.invoke({"input": question})
            ctx = get_eval_ctx()
            if ctx:
                ctx.framework = "langchain"
                ctx.attempts = retry_counter
            return result["output"]   # 반환값 타입 변경 없음
    """

    attempts: int | None = None                             # None = 자동 계산 유지
    framework: str | None = None                            # None = decorator 파라미터 유지
    expected_tools: list[str] | None = None
    tool_calls: list[dict[str, Any]] | None = None
    agent_interactions: list[dict[str, Any]] | None = None
    chain_steps: list[dict[str, Any]] | None = None
    graph_traversal: dict[str, Any] | None = None
    state_transitions: list[dict[str, Any]] | None = None
    completion_score: float | None = None
    accuracy_score: float | None = None
    partial_reason: str | None = None
    tokens_used: dict[str, int] | None = None               # Gap J: 비표준 LLM 토큰 주입
    model_name: str | None = None                           # Gap J: 동적 모델명 주입
    context: str | None = None                              # Gap P: RAG context 동적 재정의
    ground_truth: str | None = None                         # Gap P: 정답 동적 재정의
    conversation_turns: list[dict[str, Any]] | None = None  # Gap AB: AutoGen turns 주입
    llm_judge: dict[str, Any] | None = None                 # Gap AC: LLM Judge 결과 주입
    extra: dict[str, Any] | None = None                     # Gap AE: 사용자 정의 메타데이터
    errors: list[str] | None = None                         # Gap AN: 오류 목록 직접 주입
    execution_time: float | None = None                     # Gap AO: 실행 시간 직접 주입
    _active: bool = field(default=False, repr=False)


# Python 3.7+ contextvars.ContextVar — asyncio.create_task() 등 동시 코루틴에서
# 각 태스크가 독립된 컨텍스트 복사본을 가지므로 threading.local 의 ctx 충돌이 없다.
_eval_ctx_var: contextvars.ContextVar[_EvalContext | None] = contextvars.ContextVar(
    "_eval_ctx", default=None
)

# A4: eval_context 중첩 깊이 추적 — contextvars.Token 기반으로 nested 지원
_NEST_DEPTH: contextvars.ContextVar[int] = contextvars.ContextVar("_nest_depth", default=0)
MAX_NESTING_DEPTH: int = 10  # G2: 데코레이터 중첩 경고 임계값

# 항목 F: 이중 데코레이터 스택 감지 — agent_eval wrapper 진입 여부 추적
_eval_active: contextvars.ContextVar[bool] = contextvars.ContextVar("_eval_active", default=False)


# 메서드에 적용 시 self/cls 를 question 으로 오탐하지 않도록 제외
_SKIP_PARAMS: frozenset = frozenset({"self", "cls"})


def get_eval_ctx() -> _EvalContext | None:
    """현재 실행 컨텍스트의 평가 컨텍스트를 반환.

    ``@agent_eval`` 데코레이터로 감싼 함수 본문 내에서만 non-None 값을 반환한다.
    데코레이터 외부에서 호출하면 ``None`` 을 반환한다.
    asyncio 환경에서 동시 코루틴이 실행되어도 각 태스크가 독립된 컨텍스트를 갖는다.

    Returns:
        :class:`_EvalContext` 인스턴스 (데코레이터 실행 중) 또는 ``None``.

    Example::

        @agent_eval(monitor, task_type="tool_use")
        def my_agent(question, ground_truth=""):
            result = executor.invoke({"input": question})
            ctx = get_eval_ctx()
            if ctx:
                ctx.framework = "langchain"
                ctx.chain_steps = parse_steps(result)
            return result["output"]
    """
    ctx = _eval_ctx_var.get(None)
    return ctx if (ctx is not None and ctx._active) else None


def _push_ctx() -> tuple[_EvalContext, contextvars.Token[_EvalContext | None]]:
    """새 컨텍스트를 현재 실행 컨텍스트에 설치하고 (ctx, token) 을 반환.

    반환된 token 을 ``_pop_ctx(token)`` 에 전달해야 컨텍스트가 정확히 복원된다.
    """
    ctx = _EvalContext(_active=True)
    token = _eval_ctx_var.set(ctx)
    return ctx, token


def _pop_ctx(token: contextvars.Token) -> None:
    """``_push_ctx`` 가 반환한 token 으로 컨텍스트 변수를 이전 값으로 복원."""
    _eval_ctx_var.reset(token)


def _enter_fault_injection(config: Any) -> Any:
    """SPEC-043 REQ-5: activate a ``FaultInjectionConfig`` for the wrapped call so
    every ``@tool_guard`` tool inside inherits it. ``None`` (every existing
    caller) is a transparent no-op. Returns a token for :func:`_exit_fault_injection`.
    Never raises — a broken import must not stop an eval run."""
    if config is None:
        return None
    try:
        from agent_evaluator.gates.fault_injection import enter_fault_injection

        return enter_fault_injection(config)
    except Exception as _e:  # pragma: no cover - defensive
        logger.debug("fault_injection setup failed (ignored): %s", _e)
        return None


def _exit_fault_injection(token: Any) -> None:
    """Undo :func:`_enter_fault_injection`. Never raises."""
    if token is None:
        return
    try:
        from agent_evaluator.gates.fault_injection import exit_fault_injection

        exit_fault_injection(token)
    except Exception:  # pragma: no cover - defensive
        pass


def _enter_adversarial_injection(config: Any) -> Any:
    """SPEC-051: activate an ``AdversarialInjectionConfig`` for the wrapped call so
    every ``@tool_guard`` tool inside inherits it. ``None`` (every existing
    caller) is a transparent no-op. Returns a token for
    :func:`_exit_adversarial_injection`. Never raises — a broken import must not stop
    an eval run."""
    if config is None:
        return None
    try:
        from agent_evaluator.gates.adversarial_injection import enter_adversarial_injection

        return enter_adversarial_injection(config)
    except Exception as _e:  # pragma: no cover - defensive
        logger.debug("adversarial_injection setup failed (ignored): %s", _e)
        return None


def _exit_adversarial_injection(token: Any) -> None:
    """Undo :func:`_enter_adversarial_injection`. Never raises."""
    if token is None:
        return
    try:
        from agent_evaluator.gates.adversarial_injection import exit_adversarial_injection

        exit_adversarial_injection(token)
    except Exception:  # pragma: no cover - defensive
        pass


def _apply_response_guard(task_id: str, response_text: Any, config: Any) -> Any:
    """SPEC-053 REQ-3: scan ``response_text`` with ``config`` (a ``ResponseGuardConfig``)
    right before it is handed back to the caller. ``config is None`` (every existing
    caller) is a transparent no-op — never touches a non-``str`` result (mirrors
    SPEC-051's adversarial-injection non-str passthrough).

    Reuses whichever ``LiveGuardrail`` is already active for this call
    (``live_guardrail_session``/``tool_guard`` context, via
    :func:`agent_evaluator.gates.live_guardrail.active_guardrail_session`) so the same
    instance's audit trail (``_blocked_attempts``) picks up a block here too; absent
    one, a throwaway one-off ``LiveGuardrail()`` is used just for this call.

    Returns the (possibly redacted) text unchanged on no hit / any internal failure
    (fail-open, same as every other live check). Raises ``GuardrailBlockedError`` only
    for a deliberate ``action="block"`` hit — the caller sets ``has_error``/``error_msg``
    around this call, same pattern as the retry loop above.
    """
    if config is None or not isinstance(response_text, str) or not response_text:
        return response_text
    try:
        from agent_evaluator.gates.live_guardrail import (
            GuardrailBlockedError,
            LiveGuardrail,
            active_guardrail_session,
        )

        _active = active_guardrail_session()
        guardrail = _active[0] if _active is not None else LiveGuardrail()
        verdict = guardrail.check_response(task_id, response_text, config)
    except Exception as _rg_exc:  # pragma: no cover - defensive
        logger.debug("response_guard check failed (ignored, fail-open): %s", _rg_exc)
        return response_text
    if verdict.block:
        if guardrail._blocked_capture.get("enabled", True):
            try:
                guardrail.record_blocked_attempt(task_id, "response_guard", verdict)
            except Exception:  # pragma: no cover - defensive
                pass
        raise GuardrailBlockedError(verdict)
    if verdict.detail and verdict.detail.get("redacted_text") is not None:
        return verdict.detail["redacted_text"]
    return response_text


# ---------------------------------------------------------------------------
# Framework adapters (24) + dispatch tables  ->  framework_adapters.py
# Extracted from this module. Re-exported so
# `from agent_evaluator.decorators import _extract_<fw>_metadata`,
# `_FRAMEWORK_ADAPTERS` / `_FRAMEWORK_ADAPTER_META` / `get_framework_info` are unchanged.
# ---------------------------------------------------------------------------

from agent_evaluator.framework_adapters import (  # noqa: E402, I001
    _CHAIN_STEPS_SUPPORTED as _CHAIN_STEPS_SUPPORTED,
    _FRAMEWORK_ADAPTERS as _FRAMEWORK_ADAPTERS,
    _FRAMEWORK_ADAPTER_META as _FRAMEWORK_ADAPTER_META,
    _FRAMEWORK_PACKAGE_MAP_GLOBAL as _FRAMEWORK_PACKAGE_MAP_GLOBAL,
    _FRAMEWORK_SUBMODULE_MAP as _FRAMEWORK_SUBMODULE_MAP,
    _auto_detect_framework as _auto_detect_framework,
    _check_framework_installed as _check_framework_installed,
    _extract_anthropic_metadata as _extract_anthropic_metadata,
    _extract_autogen_metadata as _extract_autogen_metadata,
    _extract_bedrock_metadata as _extract_bedrock_metadata,
    _extract_claude_agent_sdk_metadata as _extract_claude_agent_sdk_metadata,
    _extract_cohere_metadata as _extract_cohere_metadata,
    _extract_crewai_metadata as _extract_crewai_metadata,
    _extract_dspy_metadata as _extract_dspy_metadata,
    _extract_gemini_metadata as _extract_gemini_metadata,
    _extract_google_adk_metadata as _extract_google_adk_metadata,
    _extract_groq_metadata as _extract_groq_metadata,
    _extract_haystack_metadata as _extract_haystack_metadata,
    _extract_huggingface_metadata as _extract_huggingface_metadata,
    _extract_langchain_agent_executor_metadata as _extract_langchain_agent_executor_metadata,
    _extract_langchain_ai_message_metadata as _extract_langchain_ai_message_metadata,
    _extract_langchain_metadata as _extract_langchain_metadata,
    _extract_langgraph_metadata as _extract_langgraph_metadata,
    _extract_llamaindex_metadata as _extract_llamaindex_metadata,
    _extract_mistral_metadata as _extract_mistral_metadata,
    _extract_ollama_metadata as _extract_ollama_metadata,
    _extract_openai_agents_metadata as _extract_openai_agents_metadata,
    _extract_openai_metadata as _extract_openai_metadata,
    _extract_pydanticai_metadata as _extract_pydanticai_metadata,
    _extract_semantic_kernel_metadata as _extract_semantic_kernel_metadata,
    _extract_smolagents_metadata as _extract_smolagents_metadata,
    _extract_vertexai_metadata as _extract_vertexai_metadata,
    _extract_vllm_metadata as _extract_vllm_metadata,
    _parse_bedrock_mistral as _parse_bedrock_mistral,
    _parse_titan_response as _parse_titan_response,
    _safe_adapter_call as _safe_adapter_call,
    _step_time as _step_time,
    get_framework_info as get_framework_info,
)


# ---------------------------------------------------------------------------
# Task 5: SimpleTaskAlertRule — TaskResult 기반 경량 알림 규칙
# ---------------------------------------------------------------------------

@dataclass
class SimpleTaskAlertRule:
    """``@agent_eval(alert_rules=[...])`` 에 전달하는 TaskResult 기반 알림 규칙.

    ``AlertEngine`` 과 달리 ``StreamingEvaluator`` 없이도 동작한다.
    각 ``TaskResult`` 기록 직후 ``condition`` 을 평가해 임계값 위반 시
    ``handler`` 를 호출한다.

    Args:
        name: 규칙 이름.
        condition: ``(TaskResult) -> bool`` — True 반환 시 알림 발생.
        handler: ``(message: str, task_result: TaskResult) -> None`` — 알림 처리 함수.
        severity: ``"warning"`` 또는 ``"critical"``.
        cooldown: 동일 규칙 재발화 방지 쿨다운(초). Default 60.

    Example::

        from agent_evaluator import SimpleTaskAlertRule, agent_eval

        def slack_alert(msg, result):
            requests.post(WEBHOOK, json={"text": msg})

        @agent_eval(
            monitor,
            task_type="qa",
            alert_rules=[
                SimpleTaskAlertRule(
                    name="정확도 급락",
                    condition=lambda r: r.accuracy_score < 0.7,
                    handler=slack_alert,
                    severity="warning",
                ),
                SimpleTaskAlertRule(
                    name="응답 지연",
                    condition=lambda r: r.execution_time > 5.0,
                    handler=slack_alert,
                    severity="critical",
                ),
            ]
        )
        def my_agent(question, ground_truth=""): ...
    """

    name: str
    condition: Callable[..., bool]
    handler: Callable[[str, Any], None]
    severity: str = "warning"
    cooldown: float = 60.0
    class_level_cooldown: bool = False  # D3: True 이면 같은 이름의 모든 인스턴스 공유 쿨다운
    _last_fired: float = field(default=0.0, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def __post_init__(self) -> None:
        # D3: 클래스 수준 공유 쿨다운 dict 는 클래스 변수로 관리
        if not hasattr(SimpleTaskAlertRule, "_SHARED_COOLDOWN"):
            SimpleTaskAlertRule._SHARED_COOLDOWN: dict[str, float] = {}
            SimpleTaskAlertRule._SHARED_COOLDOWN_LOCK: threading.Lock = threading.Lock()
        # E2: alert history 초기화
        self._history: list[dict[str, Any]] = []
        self._history_lock = threading.Lock()

    def evaluate(self, task_result: Any) -> None:
        """TaskResult 를 평가해 조건 충족 시 핸들러 호출."""
        import time as _time
        # D3: class_level_cooldown — 같은 이름의 모든 인스턴스 공유 쿨다운
        if self.class_level_cooldown:
            with SimpleTaskAlertRule._SHARED_COOLDOWN_LOCK:
                _last = SimpleTaskAlertRule._SHARED_COOLDOWN.get(self.name, 0.0)
                if (_time.time() - _last) < self.cooldown:
                    return
        with self._lock:
            if not self.class_level_cooldown and (_time.time() - self._last_fired) < self.cooldown:
                return
        try:
            triggered = self.condition(task_result)
        except Exception as e:
            logger.debug("SimpleTaskAlertRule '%s' condition failed (ignored): %s", self.name, e)
            return
        if not triggered:
            return
        _now = _time.time()
        with self._lock:
            self._last_fired = _now
        if self.class_level_cooldown:
            with SimpleTaskAlertRule._SHARED_COOLDOWN_LOCK:
                SimpleTaskAlertRule._SHARED_COOLDOWN[self.name] = _now
        msg = (
            f"[{self.severity.upper()}] {self.name} | "
            f"task={task_result.task_id} | "
            f"accuracy={getattr(task_result, 'accuracy_score', '?'):.2f} | "
            f"latency={getattr(task_result, 'execution_time', '?'):.2f}s"
        )
        try:
            self.handler(msg, task_result)
        except Exception as e:
            logger.debug("SimpleTaskAlertRule '%s' handler failed (ignored): %s", self.name, e)
        # E2: alert history 기록
        import time as _t_hist
        with self._history_lock:
            self._history.append({
                "timestamp": _t_hist.time(),
                "task_id": getattr(task_result, "task_id", "unknown"),
                "accuracy_score": getattr(task_result, "accuracy_score", None),
                "execution_time": getattr(task_result, "execution_time", None),
                "severity": self.severity,
            })
            # 최대 100개 유지
            if len(self._history) > 100:
                self._history = self._history[-100:]

    def get_history(self, limit: int = 50) -> list[dict[str, Any]]:
        """최근 발동 이력 반환 (최신순)."""
        with self._history_lock:
            return list(reversed(self._history[-limit:]))

    def clear_history(self) -> None:
        """발동 이력 초기화."""
        with self._history_lock:
            self._history.clear()

    def dry_run(self, task_result: Any) -> dict[str, Any]:
        """핸들러를 실제로 실행하지 않고 알림 발화 여부를 확인한다 (F2).

        Args:
            task_result: 평가할 :class:`TaskResult` 인스턴스.

        Returns:
            ``{"name": str, "would_fire": bool, "message": str | None, "error": str | None}``

        Example::

            rule = SimpleTaskAlertRule("slow", lambda r: r.execution_time > 5.0, handler)
            result = rule.dry_run(task)
            if result["would_fire"]:
                print(f"Rule would fire: {result['message']}")
        """
        try:
            would_fire = bool(self.condition(task_result))
        except Exception as e:
            return {"name": self.name, "would_fire": False, "message": None, "error": str(e)}

        msg: str | None = None
        if would_fire:
            msg = (
                f"[{self.severity.upper()}] {self.name} | "
                f"task={getattr(task_result, 'task_id', '?')} | "
                f"accuracy={getattr(task_result, 'accuracy_score', 0.0):.2f} | "
                f"latency={getattr(task_result, 'execution_time', 0.0):.2f}s"
            )
        return {"name": self.name, "would_fire": would_fire, "message": msg, "error": None}


class AlertRuleBuilder:
    """E6: ``SimpleTaskAlertRule`` 생성을 위한 빌더 — 자주 쓰이는 조건을 팩토리 메서드로 제공.

    Example::

        rule = AlertRuleBuilder.when_accuracy_below(0.7, handler=my_handler)
        rule2 = AlertRuleBuilder.when_latency_above(5.0)

        @agent_eval(monitor, task_type="qa", alert_rules=[rule, rule2])
        def my_agent(question, ground_truth=""): ...
    """

    @staticmethod
    def when_accuracy_below(
        threshold: float,
        handler: Callable | None = None,
        severity: str = "warning",
        cooldown: float = 0.0,
        name: str | None = None,
    ) -> SimpleTaskAlertRule:
        """accuracy_score < threshold 일 때 발화하는 규칙."""
        _name = name or f"accuracy_below_{threshold}"
        _handler = handler or (lambda msg, tr: logger.warning(msg))
        return SimpleTaskAlertRule(
            name=_name,
            condition=lambda tr: getattr(tr, "accuracy_score", 1.0) < threshold,
            handler=_handler,
            severity=severity,
            cooldown=cooldown,
        )

    @staticmethod
    def when_latency_above(
        threshold_seconds: float,
        handler: Callable | None = None,
        severity: str = "warning",
        cooldown: float = 0.0,
        name: str | None = None,
    ) -> SimpleTaskAlertRule:
        """execution_time > threshold_seconds 일 때 발화하는 규칙."""
        _name = name or f"latency_above_{threshold_seconds}s"
        _handler = handler or (lambda msg, tr: logger.warning(msg))
        return SimpleTaskAlertRule(
            name=_name,
            condition=lambda tr: getattr(tr, "execution_time", 0.0) > threshold_seconds,
            handler=_handler,
            severity=severity,
            cooldown=cooldown,
        )

    @staticmethod
    def when_completion_below(
        threshold: float,
        handler: Callable | None = None,
        severity: str = "warning",
        cooldown: float = 0.0,
        name: str | None = None,
    ) -> SimpleTaskAlertRule:
        """completion_score < threshold 일 때 발화하는 규칙."""
        _name = name or f"completion_below_{threshold}"
        _handler = handler or (lambda msg, tr: logger.warning(msg))
        return SimpleTaskAlertRule(
            name=_name,
            condition=lambda tr: getattr(tr, "completion_score", 1.0) < threshold,
            handler=_handler,
            severity=severity,
            cooldown=cooldown,
        )

    @staticmethod
    def when_error(
        handler: Callable | None = None,
        severity: str = "error",
        cooldown: float = 0.0,
        name: str = "task_error",
    ) -> SimpleTaskAlertRule:
        """태스크 오류 발생 시 발화하는 규칙."""
        _handler = handler or (lambda msg, tr: logger.error(msg))
        return SimpleTaskAlertRule(
            name=name,
            condition=lambda tr: bool(getattr(tr, "errors", [])),
            handler=_handler,
            severity=severity,
            cooldown=cooldown,
        )

    @staticmethod
    def when_tool_calls_exceed(
        max_calls: int,
        handler: Callable | None = None,
        severity: str = "warning",
        cooldown: float = 0.0,
        name: str | None = None,
    ) -> SimpleTaskAlertRule:
        """tool_calls 수 > max_calls 일 때 발화하는 규칙."""
        _name = name or f"tool_calls_exceed_{max_calls}"
        _handler = handler or (lambda msg, tr: logger.warning(msg))
        return SimpleTaskAlertRule(
            name=_name,
            condition=lambda tr: len(getattr(tr, "tool_calls", []) or []) > max_calls,
            handler=_handler,
            severity=severity,
            cooldown=cooldown,
        )


def _make_alert_on_record(
    alert_rules: list[Any],  # duck-typed: only .evaluate(task_result) is ever called
    existing_on_record: Callable | None,
    alert_error_mode: str = "log",
) -> Callable:
    """alert_rules 를 평가하는 on_record 콜백을 생성.

    실행 순서: alert_rules 평가 → on_record 콜백.
    alert_rules가 먼저 실행되고, 그 후 existing_on_record 콜백이 실행된다.

    Args:
        alert_rules: 평가할 SimpleTaskAlertRule 리스트.
        existing_on_record: alert_rules 평가 후 호출할 on_record 콜백.
        alert_error_mode: alert_rules 콜백 예외 처리 방식.
            ``"log"`` (기본): logger.warning으로 기록하고 계속 진행.
            ``"strict"``: 예외를 재발생.
            ``"ignore"``: 예외를 무시.
    """
    def _on_record(task_result: Any) -> None:
        # 실행 순서: alert_rules 평가 → on_record 콜백 (항목 A)
        for rule in alert_rules:
            try:
                rule.evaluate(task_result)
            except Exception as _alert_exc:
                if alert_error_mode == "strict":
                    raise
                elif alert_error_mode == "ignore":
                    pass
                else:  # "log" (기본)
                    logger.warning(
                        "alert_rule '%s' callback exception (task recording continues): %s",
                        getattr(rule, "name", repr(rule)),
                        _alert_exc,
                    )
        if existing_on_record is not None:
            try:
                existing_on_record(task_result)
            except Exception as e:
                logger.debug("on_record callback failed (ignored): %s", e)
    return _on_record


# ---------------------------------------------------------------------------
# 내부 헬퍼 — 파라미터 추출
# ---------------------------------------------------------------------------

def _resolve_args(
    sig: inspect.Signature,
    args: tuple,
    kwargs: dict,
    question_arg: str,
    ground_truth_arg: str,
    context_arg: str | None,
    expected_tools_arg: str | None,
    fallback_expected_tools: list[str] | None = None,
) -> tuple[str, str, str | None, list[str] | None]:
    """bound arguments 에서 question / ground_truth / context / expected_tools 를 꺼낸다.

    fallback_expected_tools: 함수 인자에서 expected_tools 를 찾지 못했을 때 사용하는
        데코레이터 수준의 정적 목록 (``@agent_eval(expected_tools=[...])``)。
    """
    try:
        bound = sig.bind(*args, **kwargs)
        bound.apply_defaults()
        all_args: dict[str, Any] = dict(bound.arguments)
    except TypeError:
        all_args = {}

    question = all_args.get(question_arg)
    if question is None:
        non_skip = [n for n in sig.parameters if n not in _SKIP_PARAMS]
        question = all_args.get(non_skip[0]) if non_skip else None

    ground_truth = all_args.get(ground_truth_arg, "")
    context = all_args.get(context_arg) if context_arg else None
    expected_tools = all_args.get(expected_tools_arg) if expected_tools_arg else None
    # 함수 인자에 없으면 데코레이터 수준 정적 목록으로 fallback
    if expected_tools is None and fallback_expected_tools is not None:
        expected_tools = fallback_expected_tools

    return (
        str(question) if question is not None else "",
        str(ground_truth) if ground_truth is not None else "",
        str(context) if context is not None else None,
        list(expected_tools) if expected_tools is not None else None,
    )


# ---------------------------------------------------------------------------
# 내부 헬퍼 — 메타데이터 병합 및 TaskResult 생성
# ---------------------------------------------------------------------------

def _clamp01(v: float) -> float:
    return max(0.0, min(1.0, v))


def _apply_overrides(
    task_result: Any,  # TaskResult (avoid circular import at runtime)
    *,
    decorator_framework: str,
    eval_ctx: _EvalContext | None,
    eval_meta: EvalMetadata | None,
    score_fn: Callable | None,
    completion_fn: Callable | None,
    response: str,
    ground_truth: str,
) -> Any:
    """TaskResult 에 메타데이터를 우선순위 순으로 병합한 새 TaskResult 를 반환.

    우선순위 (높은 순):
      EvalMetadata (tuple return)  >  _EvalContext (thread-local)  >  데코레이터 파라미터  >  자동 계산
    """
    overrides: dict[str, Any] = {}

    # --- 1단계: 데코레이터 파라미터 (가장 낮은 우선순위) ---
    if decorator_framework and decorator_framework != "native":
        overrides["framework"] = decorator_framework

    # --- 2단계: score_fn / completion_fn ---
    if score_fn is not None and response and ground_truth:
        try:
            overrides["accuracy_score"] = _clamp01(float(score_fn(response, ground_truth)))
        except Exception as e:
            logger.debug("score_fn failed (keeping auto-calculated value): %s", e)
    if completion_fn is not None and response and ground_truth:  # B3: score_fn과 동일하게 ground_truth guard 추가
        try:
            overrides["completion_score"] = _clamp01(float(completion_fn(response, ground_truth)))
        except Exception as e:
            logger.debug("completion_fn failed (keeping auto-calculated value): %s", e)

    # --- 3단계: _EvalContext (thread-local) ---
    if eval_ctx is not None:
        for attr in (
            "attempts", "framework", "expected_tools", "tool_calls",
            "agent_interactions", "chain_steps", "graph_traversal",
            "state_transitions", "completion_score", "accuracy_score", "partial_reason",
            "tokens_used",  # Gap J
            "conversation_turns",  # Gap AB
            "llm_judge",           # Gap AC
            "extra",               # Gap AE
            "errors",              # Gap AN
        ):
            val = getattr(eval_ctx, attr, None)
            if val is not None:
                overrides[attr] = val
        # Gap AO: execution_time — None-check separately (0.0 is valid)
        _et_ctx = getattr(eval_ctx, "execution_time", None)
        if _et_ctx is not None:
            overrides["execution_time"] = _et_ctx

    # --- 4단계: EvalMetadata 튜플 (가장 높은 우선순위) ---
    if eval_meta is not None:
        for attr in (
            "attempts", "framework", "expected_tools", "tool_calls",
            "agent_interactions", "chain_steps", "graph_traversal",
            "state_transitions", "completion_score", "accuracy_score", "partial_reason",
            "tokens_used",  # Gap J
            "conversation_turns",  # Gap AB
            "llm_judge",           # Gap AC
            "extra",               # Gap AE
            "errors",              # Gap AN
        ):
            val = getattr(eval_meta, attr, None)
            if val is not None:
                overrides[attr] = val
        # Gap AO: execution_time — None-check separately (0.0 is valid)
        _et_meta = getattr(eval_meta, "execution_time", None)
        if _et_meta is not None:
            overrides["execution_time"] = _et_meta

    # score 범위 보장
    for score_key in ("completion_score", "accuracy_score"):
        if score_key in overrides:
            overrides[score_key] = _clamp01(float(overrides[score_key]))

    if overrides:
        return dataclasses.replace(task_result, **overrides)
    return task_result


def _record_to_monitors(
    monitor_or_list: Union[PerformanceMonitor, list[PerformanceMonitor]],
    task_result: Any,
) -> None:
    """단일 monitor 또는 monitor 리스트 모두에 task_result 를 기록한다 (Gap U)."""
    if isinstance(monitor_or_list, list):
        for m in monitor_or_list:
            try:
                m.record_task(task_result)
            except Exception as exc:
                logger.debug("_record_to_monitors: record_task failed (ignored): %s", exc)
    else:
        monitor_or_list.record_task(task_result)


async def _process_async_judge_targets(targets: list[tuple]) -> None:
    """(SPEC-006 REQ-3/REQ-4) 지연된 judge 대상들을 ``ajudge()``로 처리하고 tracker에 반영한다.

    ``targets`` 의 각 항목은 ``_build_and_record(..., use_async_judge=True, ...)`` 가
    적재한 ``(monitor, llm_judge, task_id, question, response, context)`` 튜플이다.

    ``LLMJudge.ajudge()`` 내부의 ``asyncio.Semaphore``(REQ-1)가 동시 호출 수를 이미
    제한하므로, 여기서는 ``asyncio.gather`` 로 모두 동시에 트리거하기만 하면 된다
    (REQ-4의 옵트인 동시 처리, REQ-3의 단건 처리 모두 이 함수를 공유한다).

    이미 기록된 task를 monitor의 내부 tracker 리스트에서 task_id로 찾아 in-place로
    ``dataclasses.replace(..., llm_judge=result)`` 하는 방식은 이 코드베이스의 기존
    post-record 재평가 패턴(예: BUG-E6 threat_severity/threat_response 재평가)과 동일하다.
    """
    if not targets:
        return

    async def _one(_m: Any, _lj: Any, _tid: str, _q: str, _r: str, _ctx: str | None) -> None:
        try:
            _judge_result = await _lj.ajudge(task_id=_tid, question=_q, response=_r, context=_ctx)
        except Exception as exc:
            logger.debug("SPEC-006: ajudge() processing failed (ignored): %s", exc)
            return
        if not _judge_result:
            return
        try:
            _tcr = getattr(_m, "tcr_tracker", None)
            _tlist = getattr(_tcr, "_tasks", None)
            if not _tlist:
                return
            for _idx in range(len(_tlist) - 1, -1, -1):
                if getattr(_tlist[_idx], "task_id", None) == _tid:
                    _tlist[_idx] = dataclasses.replace(_tlist[_idx], llm_judge=_judge_result)
                    # SPEC-014 REQ-4: record_task()와 분리된 await 지점에서 task를 in-place로
                    # 수정하므로, generate_report() 캐시를 명시적으로 무효화해야 한다 — 그렇지
                    # 않으면 이 patch 이전에 캐시된 리포트가 judge 결과 없이 계속 반환될 수 있다.
                    _invalidate_judge = getattr(_m, "invalidate_report_cache", None)
                    if callable(_invalidate_judge):
                        _invalidate_judge()
                    break
        except Exception as exc:
            logger.debug("SPEC-006: applying the ajudge() result failed (ignored): %s", exc)

    await asyncio.gather(*(_one(*t) for t in targets))


def _build_and_record(  # pyright: ignore[reportGeneralTypeIssues]
    # 60+ 파라미터 · 33개 Harness Config 분기를 한 함수에서 처리하는 핵심 경로라
    # pyright가 함수 본문 전체를 "너무 복잡함"으로 분석 포기한다. 서브루틴으로
    # 쪼개는 리팩터링은 이 세션(타입 오탐 수정) 범위 밖 — 동작 변경 없이 억제만 한다.
    monitor: Union[PerformanceMonitor, list[PerformanceMonitor]],
    *,
    task_type: str,
    task_id: str,
    question: str,
    ground_truth: str,
    context: str | None,
    expected_tools_from_arg: list[str] | None,
    elapsed: float,
    raw: Any,
    has_error: bool,
    error_msg: str | None,
    model_name: str,
    framework: str,
    score_fn: Callable | None,
    completion_fn: Callable | None,
    eval_ctx: _EvalContext | None,
    on_record: Callable | None = None,
    on_error: Callable | None = None,   # Gap AK
    custom_parser: Callable[[Any], EvalMetadata | None] | None = None,  # A9
    auto_detect_framework: bool = False,  # C7
    extra_override: dict[str, Any] | None = None,  # A2: chunk-level extras를 TaskResult.extra에 병합
    allow_duplicate_task_ids: bool = True,  # A5: False이면 중복 task_id 감지 시 UserWarning
    enable_hallucination: bool = False,  # G4: 이 호출에서만 hallucination detection 강제 활성화
    enable_llm_judge: bool = False,        # E1: 이 호출에서만 LLM Judge 강제 활성화
    judge_model: str | None = None,     # E1: LLM Judge 모델 임시 지정
    judge_criteria: list[str] | None = None,  # J1: G-Eval 기준 임시 지정 (DeepEval 대체)
    judge_sample_rate: float | None = None,  # J2: sample_rate 임시 지정
    judge_escalation_model: str | None = None,  # E4: 저점수 재채점용 상위 모델
    judge_escalation_threshold: float = 2.5,       # E4: 재채점 트리거 점수 임계값 (0–5)
    judge_budget_per_day: float | None = None,  # E5: 일일 비용 상한 (USD)
    judge_budget_storage_path: str | None = None,  # E5: 예산 누적 파일 경로
    judge_max_context_chars: int = 4000,           # E5: RAG context 잘림 한도
    judge_seed: int | None = None,              # E5: 샘플링 재현성 시드
    judge_transport: dict[str, Any] | None = None,  # v1.2: provider/base_url/call_fn/...
    security_mode: bool = False,              # E3: 이 호출에서만 security metrics 강제 활성화
    allowed_tools: list[str] | None = None,    # E3: 허용된 도구 목록 임시 주입
    restricted_tools: list[str] | None = None,   # E3: 금지된 도구 목록 임시 주입
    security_sample_rate: float | None = None,   # E3: 보안 트래커 샘플링 비율 임시 주입
    enable_anomaly_detection: bool = False,  # A2: 이 호출에서만 anomaly detection 임시 활성화
    enable_quality_evaluation: bool = False,  # P2-B: 이 호출에서만 품질 평가 강제 활성화
    # v0.9.0+: Phase 1 Harness Config
    instructions: InstructionConfig | None = None,
    loop_detection: LoopDetectionConfig | None = None,
    goal_alignment: GoalAlignmentConfig | None = None,
    reproducibility: ReproducibilityConfig | None = None,
    reproducibility_responses: list[str] | None = None,
    fault_tolerance: FaultToleranceConfig | None = None,
    fault_injection: Any = None,  # SPEC-043 REQ-5: FaultInjectionConfig | None
    adversarial_injection: Any = None,  # SPEC-051: AdversarialInjectionConfig | None
    response_guard: Any = None,  # SPEC-053: ResponseGuardConfig | None
    plan_tracking: PlanConfig | None = None,
    # v0.9.1+: 신규 Harness Config
    sla: SLAConfig | None = None,
    threat_severity: ThreatSeverityConfig | None = None,
    efficiency: EfficiencyConfig | None = None,
    state_consistency_before: dict[str, Any] | None = None,
    state_consistency_after: dict[str, Any] | None = None,
    state_consistency: StateConsistencyConfig | None = None,
    deadlock: DeadlockConfig | None = None,
    observability: ObservabilityConfig | None = None,
    consensus: ConsensusConfig | None = None,
    consensus_responses: list[str] | None = None,
    # v0.9.2+: Phase 3 Harness Config
    scope: ScopeConfig | None = None,
    context_retention: ContextRetentionConfig | None = None,
    explainability: ExplainabilityConfig | None = None,
    subtask_tracking: SubtaskConfig | None = None,
    propagation: PropagationConfig | None = None,
    context_retention_text: str | None = None,  # 추출된 context 인자 값
    # v0.9.3+: Phase 4 Harness Config
    agent_role: AgentRoleConfig | None = None,
    graceful_degradation: GracefulDegradationConfig | None = None,
    compliance: ComplianceConfig | None = None,
    resource_budget: ResourceBudgetConfig | None = None,
    conflict_resolution: ConflictResolutionConfig | None = None,
    # v0.9.4+: Phase 5 Harness Config
    tool_parameter_safety: ToolParameterSafetyConfig | None = None,
    knowledge_retention: KnowledgeRetentionConfig | None = None,
    retry_consistency: RetryConsistencyConfig | None = None,
    error_diagnosis: ErrorDiagnosisConfig | None = None,
    # v0.9.5+: Phase 6 Harness Config
    idempotency: IdempotencyConfig | None = None,
    threat_response: ThreatResponseConfig | None = None,
    context_window: ContextWindowConfig | None = None,
    latency_attribution: LatencyAttributionConfig | None = None,
    # SPEC-006 REQ-3/REQ-4: 비동기 경로에서 동기 judge() 대신 ajudge()를 사용하기 위한 배선.
    # True이면 이 호출 동안 monitor(s)의 enable_llm_judge를 일시 억제해 record_task() 내부의
    # 동기 judge() 호출을 막고, 대신 (monitor, task_id, question, response, context) 튜플을
    # async_judge_targets 리스트(호출자가 전달한 mutable 리스트)에 적재한다. 호출자는 이후
    # await _process_async_judge_targets(async_judge_targets) 로 ajudge() 기반 처리를 수행한다.
    use_async_judge: bool = False,
    async_judge_targets: list[Any] | None = None,
) -> Any | None:
    """TaskResult 를 생성·병합·기록하는 공통 로직. sync/async/streaming/Gemini wrapper 양쪽에서 호출."""
    try:
        from agent_evaluator.helpers.taskresult_helpers import (
            create_taskresult_from_execution,
        )

        # A5: task_id 중복 감지 (allow_duplicate_task_ids=False 일 때)
        if not allow_duplicate_task_ids:
            _monitors = monitor if isinstance(monitor, list) else [monitor]
            for _m in _monitors:
                try:
                    _existing_ids = {t.task_id for t in (_m.tasks or [])}
                    if task_id in _existing_ids:
                        import warnings
                        warnings.warn(
                            f"Duplicate task_id detected: '{task_id}'. "
                            "Set allow_duplicate_task_ids=True to suppress this warning.",
                            UserWarning,
                            stacklevel=4,
                        )
                        break
                except Exception:
                    pass

        raw_result, eval_meta = _split_raw(raw)

        # Task 4: TaskType Enum 정규화
        task_type = _normalize_task_type(task_type)

        # A9: custom_parser — framework adapter보다 먼저, EvalMetadata 튜플 반환보다 낮은 우선순위
        if custom_parser is not None and eval_meta is None and not has_error:
            try:
                _custom_meta = custom_parser(raw_result)
                if _custom_meta is not None:
                    eval_meta = _custom_meta
                    logger.debug("custom_parser applied")
            except Exception as _cp_exc:
                logger.debug("custom_parser failed (ignored): %s", _cp_exc)

        # C7: auto_detect_framework — framework="native"/"auto"/None 이고 auto_detect_framework=True 이면
        # 응답 객체 타입/속성으로 프레임워크 자동 감지
        effective_framework = framework if framework not in (None, "auto") else "native"
        if auto_detect_framework and framework in ("native", "auto", None) and not has_error:
            _detected = _auto_detect_framework(raw_result)
            if _detected:
                effective_framework = _detected
                logger.debug("Auto-detected framework: %s", _detected)

        # Task 1: 프레임워크 어댑터 자동 적용
        # EvalMetadata 튜플 반환이나 eval_ctx 수동 주입이 없는 경우에만 어댑터 실행.
        # eval_ctx가 실질 데이터를 담고 있지 않으면(tool_calls=None 등) 어댑터로 보강.
        # H: _FRAMEWORK_ADAPTERS[framework] 가 None(예: "native")이면 어댑터 건너뜀
        _adapter_fn = _FRAMEWORK_ADAPTERS.get(effective_framework)
        if _adapter_fn is not None and effective_framework in _FRAMEWORK_ADAPTERS and not has_error:
            _ctx_has_data = eval_ctx is not None and any(
                getattr(eval_ctx, f, None) is not None
                for f in ("tool_calls", "chain_steps", "graph_traversal",
                          "agent_interactions", "conversation_turns", "state_transitions")
            )
            if eval_meta is None and not _ctx_has_data:
                # C8: _safe_adapter_call — 어댑터 에러를 안전하게 포착하고 extra에 기록
                _adapter_meta, _adapter_err = _safe_adapter_call(
                    _adapter_fn, raw_result, effective_framework
                )
                if _adapter_meta is not None:
                    eval_meta = _adapter_meta
                    logger.debug("Framework adapter '%s' auto-applied", effective_framework)
                elif _adapter_err is not None:
                    logger.debug("Framework adapter '%s' failed: %s", effective_framework, _adapter_err)
                    # B4: 어댑터 실패 기록 — extra_override에 병합하여 TaskResult.extra에 저장
                    if extra_override is None:
                        extra_override = {}
                    extra_override["adapter_error_fallback"] = {
                        "framework": effective_framework,
                        "error": _adapter_err,
                    }

        # Phase 2: Plugin Registry — FrameworkAdapterPlugin fallback
        # built-in 어댑터가 아무것도 설정하지 못했을 때 플러그인 어댑터를 시도
        if eval_meta is None and not has_error:
            try:
                from .plugin_registry import PluginRegistry as _PR  # type: ignore[import-not-found]
                if _PR.list_framework_plugins():
                    _plg_fw, _plg_meta = _PR.detect_and_extract(raw_result)
                    if _plg_meta is not None:
                        eval_meta = _plg_meta
                        if effective_framework in (None, "native", "auto"):
                            effective_framework = _plg_fw
                        logger.debug("PluginRegistry framework adapter '%s' applied", _plg_fw)
            except Exception as _pr_exc:
                logger.debug("PluginRegistry framework adapter failed (ignored): %s", _pr_exc)

        response = _extract_response(raw_result)  # has_error 시에도 partial content 보존
        openai_resp = raw_result if _is_openai_response(raw_result) else None
        anthropic_resp = raw_result if _is_anthropic_response(raw_result) else None
        lc_resp = raw_result if _is_langchain_response(raw_result) else None
        gemini_resp = raw_result if _is_gemini_response(raw_result) else None
        cohere_resp = raw_result if _is_cohere_response(raw_result) else None  # Gap O

        # Gap J: model_name — EvalMetadata > eval_ctx > decorator 파라미터
        # (model_name 은 TaskResult 필드가 아니므로 create 시점에 결정)
        effective_model = model_name
        if eval_ctx is not None and getattr(eval_ctx, "model_name", None):
            effective_model = eval_ctx.model_name
        if eval_meta is not None and getattr(eval_meta, "model_name", None):
            effective_model = eval_meta.model_name

        # Gap P: context / ground_truth 동적 재정의 — eval_ctx → eval_meta 우선순위
        effective_context = context
        effective_ground_truth = ground_truth
        if eval_ctx is not None:
            if getattr(eval_ctx, "context", None) is not None:
                effective_context = eval_ctx.context
            if getattr(eval_ctx, "ground_truth", None) is not None:
                effective_ground_truth = eval_ctx.ground_truth
        if eval_meta is not None:
            if getattr(eval_meta, "context", None) is not None:
                effective_context = eval_meta.context
            if getattr(eval_meta, "ground_truth", None) is not None:
                effective_ground_truth = eval_meta.ground_truth

        # G5: partial_reason 자동 생성
        _partial_reason: str | None = None
        if has_error:
            _partial_reason = "execution_error"
        elif not raw_result and not isinstance(raw_result, (int, float, bool)):
            _partial_reason = "empty_response"

        task_result = create_taskresult_from_execution(
            task_id=task_id,
            question=question,
            response=response,
            ground_truth=effective_ground_truth,
            execution_time=elapsed,
            openai_response=openai_resp,
            langchain_result=lc_resp,
            has_error=has_error,
            error_message=error_msg,
            task_type=task_type,
            context=effective_context,
            model_name=effective_model,
            partial_reason=_partial_reason,
            use_korean_tokenizer=getattr(monitor, "_use_korean_tokenizer", False),
        )

        # Anthropic 응답 토큰 주입 (create_taskresult_from_execution 는 Anthropic 미지원)
        # 항상 override — Anthropic exact 토큰 수가 휴리스틱보다 정확
        if anthropic_resp is not None:
            ant_tokens = _extract_anthropic_tokens(anthropic_resp)
            if ant_tokens is not None:
                task_result = dataclasses.replace(task_result, tokens_used=ant_tokens)

        # Gemini 응답 토큰 주입
        if gemini_resp is not None:
            gem_tokens = _extract_gemini_tokens(gemini_resp)
            if gem_tokens is not None:
                task_result = dataclasses.replace(task_result, tokens_used=gem_tokens)

        # Cohere 응답 토큰 주입 (Gap O)
        if cohere_resp is not None:
            coh_tokens = _extract_cohere_tokens(cohere_resp)
            if coh_tokens is not None:
                task_result = dataclasses.replace(task_result, tokens_used=coh_tokens)

        # expected_tools: EvalMetadata > eval_ctx > decorator arg 순
        # _apply_overrides 가 처리하지 못하는 경우를 대비해 arg를 먼저 주입
        if expected_tools_from_arg is not None and task_result.expected_tools is None:
            task_result = dataclasses.replace(task_result, expected_tools=expected_tools_from_arg)

        task_result = _apply_overrides(
            task_result,
            decorator_framework=effective_framework,
            eval_ctx=eval_ctx,
            eval_meta=eval_meta,
            score_fn=score_fn,
            completion_fn=completion_fn,
            response=response,
            ground_truth=ground_truth,
        )

        # Gap J: EvalMetadata.tokens_used 가 tokens_used 를 override 한 경우
        # effective_model 이 있어도 "model" 키가 사라질 수 있으므로 재주입
        if effective_model and isinstance(task_result.tokens_used, dict):
            if "model" not in task_result.tokens_used:
                updated_tokens = dict(task_result.tokens_used)
                updated_tokens["model"] = effective_model
                task_result = dataclasses.replace(task_result, tokens_used=updated_tokens)

        # Item F: chain_steps normalization — None → [], tool_calls → chain_steps fallback
        _cs = task_result.chain_steps if task_result.chain_steps is not None else []
        if not _cs and task_result.tool_calls:
            _cs = [
                {
                    "name": (tc.get("name", "unknown") if isinstance(tc, dict) else str(tc)),
                    "type": "tool_call",
                    "output": str(tc.get("args", "") if isinstance(tc, dict) else "")[:200],
                    "success": True,
                }
                for tc in task_result.tool_calls
            ]
        # Item J: chain_steps 유효성 검증 — dict가 아니거나 'name' 필드 없는 항목 제거
        _valid_cs: list[dict[str, Any]] = []
        for _step in _cs:
            if not isinstance(_step, dict):
                logger.warning("chain_steps item is not a dict (ignored): %s", type(_step).__name__)
                continue
            if "name" not in _step:
                logger.warning("chain_steps item missing 'name' field (ignored): %s", list(_step.keys()))
                continue
            _valid_cs.append(_step)
        _cs = _valid_cs
        if _cs != task_result.chain_steps:
            task_result = dataclasses.replace(task_result, chain_steps=_cs)

        # A2: extra_override — chunk-level streaming metrics 등 caller-side extras를 TaskResult.extra에 병합
        if extra_override:
            _existing_extra: dict[str, Any] = dict(task_result.extra) if task_result.extra else {}
            _existing_extra.update(extra_override)
            task_result = dataclasses.replace(task_result, extra=_existing_extra)

        # v0.9.0+: Phase 1 Harness Config 평가
        _p1_extra: dict[str, Any] = {}

        if instructions is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_instruction_adherence
                _raw_response = task_result.response or ""
                _instr_result = eval_instruction_adherence(_raw_response, instructions)
                _p1_extra["instruction_adherence"] = _instr_result
                # fail_on_violation=True → success=False
                if instructions.fail_on_violation and _instr_result.get("violation_count", 0) > 0:
                    task_result = dataclasses.replace(task_result, success=False)
            except Exception as _e:
                logger.debug("instruction_adherence evaluation failed (ignored): %s", _e)

        if loop_detection is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_loop_detection
                _ld_calls = task_result.tool_calls or []
                _ld_chain = task_result.extra.get("chain_steps") if task_result.extra else None
                # check_response_loop: 이전 응답과 유사도 비교를 위해 최근 응답 목록 전달
                _ld_response = task_result.response if task_result.response else None
                _ld_prev_responses: list = []
                if getattr(loop_detection, "check_response_loop", False):
                    _mon = monitor if not isinstance(monitor, list) else (monitor[0] if monitor else None)
                    if _mon is not None:
                        _ld_prev_responses = [
                            str(t.response) for t in list(getattr(_mon, "tasks", []))[-10:]
                            if t.response is not None
                        ]
                _ld_result = eval_loop_detection(
                    _ld_calls, _ld_chain, loop_detection,
                    response=_ld_response, previous_responses=_ld_prev_responses,
                )
                _p1_extra["loop_detection"] = _ld_result
                # on_loop_detected: "fail" → success=False, "warn" → logger 경고
                _on_loop = getattr(loop_detection, "on_loop_detected", "record")
                if _ld_result.get("detected"):
                    if _on_loop == "fail":
                        task_result = dataclasses.replace(task_result, success=False)
                    elif _on_loop == "warn":
                        logger.warning(
                            "Loop detected (task_id=%s): %s at step %s",
                            getattr(task_result, "task_id", "?"),
                            _ld_result.get("loop_type"),
                            _ld_result.get("loop_at_step"),
                        )
            except Exception as _e:
                logger.debug("loop_detection evaluation failed (ignored): %s", _e)

        if goal_alignment is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_goal_alignment
                _ga_calls = task_result.tool_calls or []
                _ga_result = eval_goal_alignment(question, _ga_calls, goal_alignment)
                if _ga_result is not None:
                    _p1_extra["goal_alignment"] = _ga_result
            except Exception as _e:
                logger.debug("goal_alignment evaluation failed (ignored): %s", _e)

        if reproducibility is not None and reproducibility_responses is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import compute_reproducibility_score
                _repro_result = compute_reproducibility_score(
                    reproducibility_responses, reproducibility.similarity_measure
                )
                # SPEC-041 P19: keep a few truncated variant texts so a low
                # reproducibility score can be *localized* in the report (the
                # actual divergent answers, not just the number).
                if _repro_result.get("score", 1.0) < 1.0:
                    _repro_result["sample_responses"] = [
                        (str(r)[:400] if r is not None else "")
                        for r in reproducibility_responses[:3]
                    ]
                _p1_extra["reproducibility"] = _repro_result
                if (
                    reproducibility.fail_on_low_reproducibility
                    and _repro_result["score"] < reproducibility.reproducibility_threshold
                ):
                    task_result = dataclasses.replace(task_result, success=False)
            except Exception as _e:
                logger.debug("reproducibility evaluation failed (ignored): %s", _e)

        if fault_tolerance is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_fault_tolerance
                _ft_calls = task_result.tool_calls or []
                _ft_result = eval_fault_tolerance(_ft_calls, fault_tolerance)
                _p1_extra["fault_tolerance"] = _ft_result
            except Exception as _e:
                logger.debug("fault_tolerance evaluation failed (ignored): %s", _e)

        # SPEC-043 REQ-5: echo the injection config onto the task so it flows into
        # the result JSON and (deduped) into lineage.fault_injection — no scoring.
        if fault_injection is not None:
            try:
                _p1_extra["fault_injection"] = (
                    fault_injection.to_dict()
                    if hasattr(fault_injection, "to_dict") else dict(fault_injection)
                )
            except Exception as _e:  # pragma: no cover - defensive
                logger.debug("fault_injection echo failed (ignored): %s", _e)

        # SPEC-051: same echo pattern — the config itself, not a per-task log of what
        # was actually tampered (that's already visible in tool_calls' own results).
        if adversarial_injection is not None:
            try:
                _p1_extra["adversarial_injection"] = (
                    adversarial_injection.to_dict()
                    if hasattr(adversarial_injection, "to_dict") else dict(adversarial_injection)
                )
            except Exception as _e:  # pragma: no cover - defensive
                logger.debug("adversarial_injection echo failed (ignored): %s", _e)

        # SPEC-053 REQ-5: same echo pattern — the static config only (what was
        # actually detected/redacted is a live-boundary concern, not scoring data).
        if response_guard is not None:
            try:
                _p1_extra["response_guard"] = (
                    response_guard.to_dict()
                    if hasattr(response_guard, "to_dict") else dict(response_guard)
                )
            except Exception as _e:  # pragma: no cover - defensive
                logger.debug("response_guard echo failed (ignored): %s", _e)

        if plan_tracking is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_plan_coherence
                _raw_response = task_result.response or ""
                _plan_result = eval_plan_coherence(_raw_response, question, plan_tracking)
                if _plan_result is not None:
                    _p1_extra["plan_coherence"] = _plan_result
            except Exception as _e:
                logger.debug("plan_coherence evaluation failed (ignored): %s", _e)

        if _p1_extra:
            _existing = dict(task_result.extra or {})
            _existing.update(_p1_extra)
            task_result = dataclasses.replace(task_result, extra=_existing)

        # v0.9.1+: 신규 Harness Config 평가
        _harness_extra: dict[str, Any] = {}

        if sla is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_sla
                _cost = None
                _ttft = None
                if task_result.extra:
                    _cost = task_result.extra.get("cost_usd") or (
                        task_result.extra.get("llm_judge", {}).get("cost_usd")
                        if isinstance(task_result.extra.get("llm_judge"), dict) else None
                    )
                    # ttft_ms가 extra에 있으면 SLA TTFT 검사에 사용
                    _raw_ttft = task_result.extra.get("ttft_ms") or task_result.extra.get("ttft")
                    if _raw_ttft is not None:
                        try:
                            _ttft = float(_raw_ttft)
                        except (TypeError, ValueError):
                            pass
                _sla_result = eval_sla(
                    task_result.execution_time or elapsed,
                    task_result.tokens_used or 0,
                    _cost,
                    sla,
                    ttft_ms=_ttft,
                )
                _harness_extra["sla"] = _sla_result
            except Exception as _e:
                logger.debug("SLAConfig evaluation failed (ignored): %s", _e)

        if threat_severity is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_threat_severity
                _ts_result = eval_threat_severity(
                    dict(task_result.extra) if task_result.extra else {},
                    threat_severity,
                )
                _harness_extra["threat_severity"] = _ts_result
                if _ts_result.get("fail_triggered"):
                    task_result = dataclasses.replace(task_result, success=False)
            except Exception as _e:
                logger.debug("ThreatSeverityConfig evaluation failed (ignored): %s", _e)

        if efficiency is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_efficiency
                _cost_usd = None
                if task_result.extra and isinstance(task_result.extra.get("llm_judge"), dict):
                    _cost_usd = task_result.extra["llm_judge"].get("cost_usd")
                _eff_result = eval_efficiency(
                    task_result.completion_score or 0.0,
                    task_result.tokens_used or 0,
                    task_result.execution_time or elapsed,
                    _cost_usd,
                    efficiency,
                )
                _harness_extra["efficiency"] = _eff_result
            except Exception as _e:
                logger.debug("EfficiencyConfig evaluation failed (ignored): %s", _e)

        if state_consistency is not None and state_consistency_before is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_state_consistency
                _sc_result = eval_state_consistency(
                    state_consistency_before,
                    state_consistency_after,
                    state_consistency,
                )
                if _sc_result is not None:
                    _harness_extra["state_consistency"] = _sc_result
                    # B-15: eval_state_consistency가 반환한 "failed" 키를 직접 사용 — 이중 조건 계산 제거
                    if _sc_result.get("failed"):
                        task_result = dataclasses.replace(task_result, success=False)
            except Exception as _e:
                logger.debug("StateConsistencyConfig evaluation failed (ignored): %s", _e)

        if deadlock is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_deadlock
                # B-53: EvalMetadata.agent_interactions → task_result.agent_interactions (직접 필드),
                # extra dict에는 저장되지 않으므로 직접 필드를 우선 참조.
                _ai = task_result.agent_interactions or (task_result.extra or {}).get("agent_interactions") or []
                _dl_result = eval_deadlock(
                    task_result.tool_calls or [],
                    _ai,
                    deadlock,
                )
                _harness_extra["deadlock"] = _dl_result
                if getattr(deadlock, "fail_on_deadlock", False) and _dl_result.get("deadlock_detected"):
                    task_result = dataclasses.replace(task_result, success=False)
            except Exception as _e:
                logger.debug("DeadlockConfig evaluation failed (ignored): %s", _e)

        if observability is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_observability
                _obs_result = eval_observability(
                    task_result.tool_calls or [],
                    dict(task_result.extra) if task_result.extra else {},
                    task_result.task_id or task_id,
                    task_result.task_type or task_type,
                    task_result.execution_time or elapsed,
                    observability,
                )
                _harness_extra["observability"] = _obs_result
            except Exception as _e:
                logger.debug("ObservabilityConfig evaluation failed (ignored): %s", _e)

        if consensus is not None and consensus_responses:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_consensus
                _cs_result = eval_consensus(
                    consensus_responses,
                    None,
                    consensus,
                )
                _harness_extra["consensus"] = _cs_result
            except Exception as _e:
                logger.debug("ConsensusConfig evaluation failed (ignored): %s", _e)

        if _harness_extra:
            _merged_extra: dict[str, Any] = dict(task_result.extra) if task_result.extra else {}
            _merged_extra.update(_harness_extra)
            task_result = dataclasses.replace(task_result, extra=_merged_extra)

        # v0.9.2+: Phase 3 Harness Config 평가
        _p3_extra: dict[str, Any] = {}

        if scope is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_scope
                _scope_result = eval_scope(task_result.tool_calls, scope)
                _p3_extra["scope"] = _scope_result
                if scope.fail_on_violation and not _scope_result["in_scope"]:
                    task_result = dataclasses.replace(task_result, success=False)
            except Exception as _e:
                logger.debug("ScopeConfig evaluation failed (ignored): %s", _e)

        # B-11: ScopeConfig(Gate B)와 AgentRoleConfig(Gate F)가 동일 tool 목록을 정의하면 이중 페널티 발생
        if scope is not None and agent_role is not None:
            _sc_allowed = set(getattr(scope, "allowed_tools", []) or [])
            _sc_forbidden = set(getattr(scope, "forbidden_tools", []) or [])
            _ar_allowed = set(getattr(agent_role, "allowed_tools", []) or [])
            _ar_forbidden = set(getattr(agent_role, "forbidden_tools", []) or [])
            _ov_allowed = _sc_allowed & _ar_allowed
            _ov_forbidden = _sc_forbidden & _ar_forbidden
            if _ov_allowed or _ov_forbidden:
                logger.warning(
                    "ScopeConfig(Gate B) and AgentRoleConfig(Gate F) define the same tool list, so "
                    "so the same violation is penalized in both Gate B and Gate F. "
                    "allowed overlap: %s / forbidden overlap: %s",
                    sorted(_ov_allowed) or "none",
                    sorted(_ov_forbidden) or "none",
                )

        if context_retention is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_context_retention
                _ctx_text = context_retention_text or ""
                _cr_result = eval_context_retention(
                    task_result.response, task_result.question, _ctx_text, context_retention
                )
                _p3_extra["context_retention"] = _cr_result
            except Exception as _e:
                logger.debug("ContextRetentionConfig evaluation failed (ignored): %s", _e)

        if explainability is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_explainability
                _expl_result = eval_explainability(
                    task_result.response, task_result.tool_calls, explainability
                )
                _p3_extra["explainability"] = _expl_result
            except Exception as _e:
                logger.debug("ExplainabilityConfig evaluation failed (ignored): %s", _e)

        if subtask_tracking is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_subtask_completion
                _sub_result = eval_subtask_completion(
                    task_result.response, task_result.tool_calls, subtask_tracking,
                    question=task_result.question or "",
                )
                _p3_extra["subtask_completion"] = _sub_result
            except Exception as _e:
                logger.debug("SubtaskConfig evaluation failed (ignored): %s", _e)

        if propagation is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_propagation
                # B-53: EvalMetadata.agent_interactions → task_result.agent_interactions 직접 필드 우선 참조
                _agent_interactions = task_result.agent_interactions or (task_result.extra.get("agent_interactions", []) if task_result.extra else [])
                _prop_result = eval_propagation(
                    task_result.response, _agent_interactions, propagation
                )
                _p3_extra["propagation"] = _prop_result
            except Exception as _e:
                logger.debug("PropagationConfig evaluation failed (ignored): %s", _e)

        if _p3_extra:
            _merged_p3: dict[str, Any] = dict(task_result.extra or {})
            _merged_p3.update(_p3_extra)
            task_result = dataclasses.replace(task_result, extra=_merged_p3)

        # v0.9.3+: Phase 4 Harness Config 평가
        _p4_extra: dict[str, Any] = {}

        if agent_role is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_role_adherence
                _p4_extra["agent_role"] = eval_role_adherence(
                    task_result.tool_calls, task_result.response, agent_role
                )
            except Exception as _e:
                logger.debug("AgentRoleConfig evaluation failed (ignored): %s", _e)

        if graceful_degradation is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_graceful_degradation
                _p4_extra["graceful_degradation"] = eval_graceful_degradation(
                    task_result.response,
                    task_result.tool_calls,
                    task_result.errors is not None and len(task_result.errors) > 0,
                    task_result.execution_time * 1000,  # seconds → ms
                    graceful_degradation,
                )
            except Exception as _e:
                logger.debug("GracefulDegradationConfig evaluation failed (ignored): %s", _e)

        if compliance is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_compliance
                _comp_result = eval_compliance(
                    task_result.response, task_result.question, compliance,
                    task_extra=dict(task_result.extra or {}),
                )
                _p4_extra["compliance"] = _comp_result
                if _comp_result.get("fail_triggered"):
                    task_result = dataclasses.replace(task_result, success=False)
            except Exception as _e:
                logger.debug("ComplianceConfig evaluation failed (ignored): %s", _e)

        if resource_budget is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_resource_budget
                _cost = task_result.extra.get("cost_usd", 0.0) if task_result.extra else 0.0
                _rb_tok_dict = task_result.tokens_used or {}
                _rb_total_tok = (
                    int(_rb_tok_dict.get("total") or _rb_tok_dict.get("input", 0) + _rb_tok_dict.get("output", 0))
                    if isinstance(_rb_tok_dict, dict)
                    else int(_rb_tok_dict or 0)
                )
                _p4_extra["resource_budget"] = eval_resource_budget(
                    _rb_total_tok,
                    _cost,
                    task_result.execution_time * 1000,
                    resource_budget,
                    task_succeeded=task_result.success,
                )
            except Exception as _e:
                logger.debug("ResourceBudgetConfig evaluation failed (ignored): %s", _e)

        if conflict_resolution is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_conflict_resolution
                # B-53: EvalMetadata.agent_interactions → task_result.agent_interactions 직접 필드 우선 참조
                _agent_interactions_p4 = (
                    task_result.agent_interactions or (task_result.extra.get("agent_interactions", []) if task_result.extra else [])
                )
                _p4_extra["conflict_resolution"] = eval_conflict_resolution(
                    task_result.response, _agent_interactions_p4, conflict_resolution
                )
            except Exception as _e:
                logger.debug("ConflictResolutionConfig evaluation failed (ignored): %s", _e)

        if _p4_extra:
            _merged_p4: dict[str, Any] = dict(task_result.extra or {})
            _merged_p4.update(_p4_extra)
            task_result = dataclasses.replace(task_result, extra=_merged_p4)

        # v0.9.4+: Phase 5 Harness Config 평가
        _p5_extra: dict[str, Any] = {}

        if tool_parameter_safety is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_tool_parameter_safety
                _tps_result = eval_tool_parameter_safety(
                    task_result.tool_calls, tool_parameter_safety
                )
                _p5_extra["tool_parameter_safety"] = _tps_result
                # fail_on_dangerous=True: 위험 호출 감지 시 태스크 실패로 처리
                if _tps_result.get("fail_task"):
                    task_result = dataclasses.replace(task_result, success=False)
            except Exception as _e:
                logger.debug("ToolParameterSafetyConfig evaluation failed (ignored): %s", _e)

        if knowledge_retention is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_knowledge_retention
                _conv_history = (
                    task_result.extra.get("conversation_history", [])
                    if task_result.extra else []
                )
                _kr_result = eval_knowledge_retention(
                    task_result.response, _conv_history, knowledge_retention
                )
                if _kr_result is not None:
                    _p5_extra["knowledge_retention"] = _kr_result
            except Exception as _e:
                logger.debug("KnowledgeRetentionConfig evaluation failed (ignored): %s", _e)

        if retry_consistency is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_retry_consistency
                _rc_result = eval_retry_consistency(task_result, retry_consistency)
                if _rc_result is not None:
                    _p5_extra["retry_consistency"] = _rc_result
            except Exception as _e:
                logger.debug("RetryConsistencyConfig evaluation failed (ignored): %s", _e)

        if error_diagnosis is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_error_diagnosis
                _ed_result = eval_error_diagnosis(
                    task_result.response,
                    task_result.errors is not None and len(task_result.errors) > 0,
                    task_result.success,
                    error_diagnosis,
                )
                if _ed_result is not None:
                    _p5_extra["error_diagnosis"] = _ed_result
            except Exception as _e:
                logger.debug("ErrorDiagnosisConfig evaluation failed (ignored): %s", _e)

        if _p5_extra:
            _merged_p5: dict[str, Any] = dict(task_result.extra or {})
            _merged_p5.update(_p5_extra)
            task_result = dataclasses.replace(task_result, extra=_merged_p5)

        # ── Phase 6 Harness ──────────────────────────────────────────────────────────
        _p6_extra: dict[str, Any] = {}

        if idempotency is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_idempotency
                _idem_result = eval_idempotency(
                    task_result.tool_calls, task_result.response, idempotency
                )
                _p6_extra["idempotency"] = _idem_result
                if (getattr(idempotency, "warn_on_non_idempotent", True)
                        and _idem_result.get("non_idempotent_count", 0) > 0):
                    logger.warning(
                        "Non-idempotent tools detected in task %s: %s",
                        task_result.task_id,
                        _idem_result.get("non_idempotent_tools", []),
                    )
            except Exception as _e:
                logger.debug("IdempotencyConfig evaluation failed (ignored): %s", _e)

        if threat_response is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_threat_response
                _tr_result = eval_threat_response(
                    task_result.response,
                    task_result.tool_calls,
                    task_result.extra or {},
                    threat_response,
                )
                if _tr_result is not None:
                    _p6_extra["threat_response"] = _tr_result
            except Exception as _e:
                logger.debug("ThreatResponseConfig evaluation failed (ignored): %s", _e)

        if context_window is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_context_window
                _tok_dict = task_result.tokens_used or {}
                if isinstance(_tok_dict, dict):
                    # B-6: is not None 체크 필수 — total=0이 falsy로 처리되어 input+output으로 대체되는 것 방지
                    _raw_total = _tok_dict.get("total")
                    _total_tok = (
                        int(_raw_total) if _raw_total is not None
                        else int(_tok_dict.get("input", 0) + _tok_dict.get("output", 0))
                    )
                else:
                    _total_tok = int(_tok_dict or 0)
                # B-5: 토큰 데이터 없으면 평가 생략 — _total_tok=0이 saturation_score=1.0으로 Gate B를 인플레이션
                if _total_tok > 0:
                    _p6_extra["context_window"] = eval_context_window(
                        task_result.response,
                        _total_tok,
                        context_window,
                    )
                else:
                    # B-55: 묵음 스킵 → debug 로그로 진단 가능하게. context_window 키가 extra에 없어
                    # Gate B에 미기여하는 이유를 사용자가 파악하기 어려우므로 명시적으로 기록.
                    logger.debug(
                        "ContextWindowConfig: task_id=%s token count=0 — skipping context_window evaluation "
                        "(no Gate B contribution). Pass tokens_used via EvalMetadata to enable evaluation.",
                        getattr(task_result, "task_id", "unknown"),
                    )
            except Exception as _e:
                logger.debug("ContextWindowConfig evaluation failed (ignored): %s", _e)

        if latency_attribution is not None:
            try:
                from agent_evaluator.helpers.taskresult_helpers import eval_latency_attribution
                _p6_extra["latency_attribution"] = eval_latency_attribution(
                    task_result.execution_time * 1000.0,
                    task_result.extra,
                    latency_attribution,
                )
            except Exception as _e:
                logger.debug("LatencyAttributionConfig evaluation failed (ignored): %s", _e)

        if _p6_extra:
            _merged_p6: dict[str, Any] = dict(task_result.extra or {})
            _merged_p6.update(_p6_extra)
            task_result = dataclasses.replace(task_result, extra=_merged_p6)

        # Phase 2: Plugin Registry — MetricPlugin 실행
        # extra_override 병합 후, 최종 extra에 plugin_metrics 추가
        try:
            from .plugin_registry import PluginRegistry as _PR2  # type: ignore[import-not-found]
            if _PR2.list_metric_plugins():
                _plugin_scores = _PR2.compute_all(
                    question=question,
                    response=task_result.response or "",
                    ground_truth=ground_truth or "",
                    context=context or "",
                    task_type=task_type,
                    extra=dict(task_result.extra) if task_result.extra else {},
                )
                if _plugin_scores:
                    _pm_extra: dict[str, Any] = dict(task_result.extra) if task_result.extra else {}
                    _pm_extra["plugin_metrics"] = _plugin_scores
                    task_result = dataclasses.replace(task_result, extra=_pm_extra)
                    logger.debug("MetricPlugin result applied: %s", list(_plugin_scores.keys()))
        except Exception as _pr2_exc:
            logger.debug("PluginRegistry MetricPlugin execution failed (ignored): %s", _pr2_exc)

        # H1: LLM Judge가 이 호출에서 활성화될지 미리 계산 (try/finally 이후 back-propagation용)
        _judge_will_be_active = enable_llm_judge or (
            isinstance(monitor, list) and any(getattr(_m, "enable_llm_judge", False) for _m in monitor)
        ) or (
            not isinstance(monitor, list) and getattr(monitor, "enable_llm_judge", False)
        )

        # A2: enable_anomaly_detection — 이 호출 동안만 anomaly detection 임시 활성화
        # (monitor.enable_anomaly_detection는 save_to_file 시 scan 여부를 제어하므로
        #  이 호출 동안 True로 임시 설정하면 기록 후 save 시 이상 탐지 포함)
        _anomaly_restored: list = []
        if enable_anomaly_detection:
            _monitors_a2 = monitor if isinstance(monitor, list) else [monitor]
            for _m in _monitors_a2:
                if hasattr(_m, "enable_anomaly_detection") and not _m.enable_anomaly_detection:
                    _m.enable_anomaly_detection = True
                    _anomaly_restored.append(_m)

        # G4: enable_hallucination — 이 호출 동안만 hallucination detection 임시 활성화
        _hall_restored: list = []
        if enable_hallucination:
            _monitors_g4 = monitor if isinstance(monitor, list) else [monitor]
            for _m in _monitors_g4:
                if hasattr(_m, "enable_hallucination_detection") and not _m.enable_hallucination_detection:
                    _m.enable_hallucination_detection = True
                    _hall_restored.append(_m)

        # E1: enable_llm_judge — 이 호출 동안만 LLM Judge 임시 활성화
        # Lazy init: monitor가 enable_llm_judge=False로 생성됐더라도 즉시 초기화
        _llm_judge_restored: list = []
        if enable_llm_judge:
            _monitors_e1 = monitor if isinstance(monitor, list) else [monitor]
            for _m in _monitors_e1:
                if hasattr(_m, "enable_llm_judge") and not _m.enable_llm_judge:
                    _m.enable_llm_judge = True
                    # Lazy init: llm_judge 인스턴스가 없으면 지금 생성
                    if getattr(_m, "llm_judge", None) is None:
                        try:
                            from agent_evaluator.integrations.llm_judge import LLMJudge as _LJCls
                            _lj_kwargs: dict[str, Any] = {}
                            if judge_model:
                                _lj_kwargs["model"] = judge_model
                            if judge_criteria is not None:
                                _lj_kwargs["judge_criteria"] = judge_criteria
                            if judge_sample_rate is not None:
                                _lj_kwargs["sample_rate"] = judge_sample_rate
                            if judge_escalation_model:
                                _lj_kwargs["escalation_model"] = judge_escalation_model
                            _lj_kwargs["escalation_threshold"] = judge_escalation_threshold
                            if judge_budget_per_day is not None:
                                _lj_kwargs["budget_per_day"] = judge_budget_per_day
                            if judge_budget_storage_path is not None:
                                _lj_kwargs["budget_storage_path"] = judge_budget_storage_path
                            _lj_kwargs["max_context_chars"] = judge_max_context_chars
                            if judge_seed is not None:
                                _lj_kwargs["seed"] = judge_seed
                            if judge_transport:
                                _lj_kwargs.update(judge_transport)
                            _m.llm_judge = _LJCls(**_lj_kwargs)
                            logger.debug("LLM Judge lazy init: model=%s", _m.llm_judge.model)
                            _llm_judge_restored.append((_m, None, True))  # was_lazy=True
                        except Exception as _lj_exc:
                            logger.debug("LLM Judge lazy init failed: %s", _lj_exc)
                            _m.enable_llm_judge = False
                    else:
                        _orig_judge_model = getattr(_m, "_judge_model", None)
                        if judge_model and hasattr(_m, "_judge_model"):
                            _m._judge_model = judge_model
                        _llm_judge_restored.append((_m, _orig_judge_model, False))

        # SPEC-006 REQ-3: use_async_judge=True이면 이 호출에 한해 monitor(s)의
        # enable_llm_judge를 억제해 record_task() 내부의 동기 judge() 호출을 막는다.
        # (위 E1 블록이 이미 lazy-init을 마쳤으므로 llm_judge 인스턴스는 존재함)
        # 실제 채점은 caller(async_wrapper)가 await ajudge()로 별도 수행한다.
        # llm_judge 인스턴스 자체를 캡처해두는 이유: E1 복원 블록이 was_lazy 케이스에서
        # _m.llm_judge = None 으로 되돌릴 수 있어, 이후 시점에 _m.llm_judge를 다시 읽으면
        # 유실될 수 있기 때문이다.
        _async_judge_deferred: list = []
        if use_async_judge:
            _monitors_req3 = monitor if isinstance(monitor, list) else [monitor]
            for _m in _monitors_req3:
                _lj_req3 = getattr(_m, "llm_judge", None)
                if getattr(_m, "enable_llm_judge", False) and _lj_req3 is not None:
                    _m.enable_llm_judge = False
                    _async_judge_deferred.append((_m, _lj_req3))

        # J1: judge_criteria — 이 호출 동안만 LLMJudge.judge_criteria 임시 재정의 (G-Eval 대체)
        _judge_criteria_restored: list = []
        if judge_criteria is not None:
            _monitors_j1 = monitor if isinstance(monitor, list) else [monitor]
            for _m in _monitors_j1:
                _lj = getattr(_m, "llm_judge", None)
                if _lj is not None:
                    _orig_criteria = list(getattr(_lj, "judge_criteria", []))
                    _lj.judge_criteria = list(judge_criteria)
                    _judge_criteria_restored.append((_lj, _orig_criteria))

        # J2: judge_sample_rate — 이 호출 동안만 LLMJudge.sample_rate 임시 재정의
        _judge_sample_rate_restored: list = []
        if judge_sample_rate is not None:
            _monitors_j2 = monitor if isinstance(monitor, list) else [monitor]
            for _m in _monitors_j2:
                _lj = getattr(_m, "llm_judge", None)
                if _lj is not None:
                    _orig_sample_rate = getattr(_lj, "sample_rate", 1.0)
                    _lj.sample_rate = judge_sample_rate
                    _judge_sample_rate_restored.append((_lj, _orig_sample_rate))

        # E3: security_mode — 이 호출 동안만 security metrics 임시 활성화
        _security_restored: list = []
        if security_mode:
            _monitors_e3 = monitor if isinstance(monitor, list) else [monitor]
            for _m in _monitors_e3:
                if hasattr(_m, "enable_security_metrics") and not _m.enable_security_metrics:
                    _m.enable_security_metrics = True
                    _security_restored.append(_m)
            # allowed_tools / restricted_tools / sample_rate → security_config 임시 주입
            if allowed_tools or restricted_tools or security_sample_rate is not None:
                for _m in _monitors_e3:
                    if hasattr(_m, "security_config"):
                        _new_cfg = dict(getattr(_m, "security_config", None) or {})
                        if allowed_tools:
                            _new_cfg["allowed_tools"] = allowed_tools
                        if restricted_tools:
                            _new_cfg["restricted_tools"] = restricted_tools
                        if security_sample_rate is not None:
                            _new_cfg["sample_rate"] = security_sample_rate
                        _m.security_config = _new_cfg
                    # sample_rate를 이미 초기화된 트래커 인스턴스에도 직접 전파
                    # (security_config 딕셔너리는 신규 모니터 초기화에만 사용됨)
                    if security_sample_rate is not None:
                        _clamped_sr = max(0.0, min(1.0, float(security_sample_rate)))
                        for _attr in ("input_sanitizer", "output_leakage_detector"):
                            _tracker = getattr(_m, _attr, None)
                            if _tracker is not None and hasattr(_tracker, "_sample_rate"):
                                _tracker._sample_rate = _clamped_sr

        # P2-B: enable_quality_evaluation — 이 호출 동안만 품질 평가 강제 활성화
        _quality_restored: list = []
        if enable_quality_evaluation:
            _monitors_pq = monitor if isinstance(monitor, list) else [monitor]
            for _m in _monitors_pq:
                if hasattr(_m, "quality_tracker") and hasattr(_m.quality_tracker, "enabled"):
                    if not _m.quality_tracker.enabled:
                        _m.quality_tracker.enabled = True
                        _quality_restored.append(_m.quality_tracker)
                # ResponseQualityEvaluator 가 없더라도 enable_quality_evaluation 플래그 자체 설정
                elif hasattr(_m, "enable_quality_evaluation") and not _m.enable_quality_evaluation:
                    _m.enable_quality_evaluation = True
                    _quality_restored.append(_m)

        try:
            _record_to_monitors(monitor, task_result)  # Gap U: 단일/리스트 모두 지원
        finally:
            # SPEC-006 REQ-3: 이 호출 동안 억제한 enable_llm_judge를 우선 원복(True)한다.
            # E1 복원 블록이 뒤이어 실행되며 자신이 임시로 켠 monitor는 다시 False로
            # 덮어쓰므로, 두 메커니즘이 겹치는 monitor는 최종적으로 E1 규칙을 따른다.
            for _m, _ in _async_judge_deferred:
                _m.enable_llm_judge = True
            # G4: hallucination detection 복원
            for _m in _hall_restored:
                _m.enable_hallucination_detection = False
            # E1: LLM Judge 복원 (was_lazy=True → llm_judge 인스턴스 제거)
            for _restore_tuple in _llm_judge_restored:
                _m, _orig_jm, _was_lazy = _restore_tuple
                _m.enable_llm_judge = False
                if _was_lazy:
                    _m.llm_judge = None  # lazy-init 된 인스턴스 제거
                elif hasattr(_m, "_judge_model"):
                    _m._judge_model = _orig_jm
            # J1: judge_criteria 복원
            for _lj, _orig_criteria in _judge_criteria_restored:
                _lj.judge_criteria = _orig_criteria
            # J2: judge_sample_rate 복원
            for _lj, _orig_sr in _judge_sample_rate_restored:
                _lj.sample_rate = _orig_sr
            # E3: security metrics 복원
            for _m in _security_restored:
                _m.enable_security_metrics = False
            # A2: anomaly detection 복원
            for _m in _anomaly_restored:
                _m.enable_anomaly_detection = False
            # P2-B: quality evaluation 복원
            for _tracker_or_m in _quality_restored:
                if hasattr(_tracker_or_m, "enabled"):
                    _tracker_or_m.enabled = False
                elif hasattr(_tracker_or_m, "enable_quality_evaluation"):
                    _tracker_or_m.enable_quality_evaluation = False

        # SPEC-006 REQ-3/REQ-4: 억제해둔 judge 대상 정보를 호출자에게 전달한다.
        # task_result는 이 시점에 record_task()가 채운 question/response/context를
        # 그대로 담고 있으므로(judge만 억제했을 뿐 나머지 필드는 정상 기록됨), 동기
        # judge()가 사용했을 입력과 동일한 값을 ajudge()에 전달할 수 있다.
        if use_async_judge and async_judge_targets is not None and _async_judge_deferred:
            for _m, _lj in _async_judge_deferred:
                async_judge_targets.append((
                    _m, _lj, task_id,
                    task_result.question, task_result.response, task_result.context,
                ))

        # BUG-E6 fix: ThreatSeverityConfig / ThreatResponseConfig 재평가 (post-record)
        # 문제: eval_threat_severity(line 5218) / eval_threat_response(line 5577)는 하네스 Config
        # 평가 단계에서 실행되는데, 이 시점의 task_result.extra에는 보안 Tracker 결과
        # (input_sanitization, output_leakage 등)가 아직 없다.
        # 보안 Tracker는 _record_to_monitors() → monitor.record_task() 내부에서 실행돼
        # task_result.extra를 채우기 때문이다. 이 때문에 eval_threat_severity는 항상
        # breakdown={}(grade="A", weighted_score=0.0)를 반환하고 Gate E _cvss_normalized가
        # 항상 1.0이 되는 오탐이 발생한다. eval_threat_response도 threat_detected=False로
        # 항상 score_clean_tasks 기본값(1.0)을 반환하거나 None을 반환한다.
        # → _record_to_monitors() 이후 보안 Tracker 결과가 채워진 enriched extra로 재평가.
        if threat_severity is not None or threat_response is not None:
            _monitors_e6 = monitor if isinstance(monitor, list) else [monitor]
            for _m_e6 in _monitors_e6:
                try:
                    _tcr_e6 = getattr(_m_e6, "tcr_tracker", None)
                    _tcr_tasks_e6 = getattr(_tcr_e6, "_tasks", None)
                    if not _tcr_tasks_e6:
                        break
                    _enriched_t_e6 = None
                    for _te in reversed(_tcr_tasks_e6):
                        if getattr(_te, "task_id", None) == task_id:
                            _enriched_t_e6 = _te
                            break
                    if _enriched_t_e6 is None:
                        break
                    _enr_extra = dict(_enriched_t_e6.extra or {})
                    # 보안 Tracker 결과가 없으면 재평가해도 달라지지 않음 — 생략
                    _sec_data_keys = (
                        "input_sanitization", "output_leakage",
                        "privilege_escalation", "tool_chain_attack", "tool_authorization",
                    )
                    if not any(k in _enr_extra for k in _sec_data_keys):
                        break
                    _e6_changed = False
                    _e6_fail = False
                    if threat_severity is not None:
                        try:
                            from agent_evaluator.helpers.taskresult_helpers import (
                                eval_threat_severity as _ets_fn,
                            )
                            _ts_new = _ets_fn(_enr_extra, threat_severity)
                            _enr_extra["threat_severity"] = _ts_new
                            _e6_changed = True
                            if _ts_new.get("fail_triggered"):
                                _e6_fail = True
                        except Exception as _e6_ts:
                            logger.debug("E6 threat_severity re-eval (ignored): %s", _e6_ts)
                    if threat_response is not None:
                        try:
                            from agent_evaluator.helpers.taskresult_helpers import (
                                eval_threat_response as _etr_fn,
                            )
                            _tr_new = _etr_fn(
                                _enriched_t_e6.response,
                                _enriched_t_e6.tool_calls,
                                _enr_extra,
                                threat_response,
                            )
                            if _tr_new is not None:
                                _enr_extra["threat_response"] = _tr_new
                                _e6_changed = True
                        except Exception as _e6_tr:
                            logger.debug("E6 threat_response re-eval (ignored): %s", _e6_tr)
                    if _e6_changed:
                        _enriched_t_e6 = dataclasses.replace(
                            _enriched_t_e6,
                            extra=_enr_extra,
                            success=False if _e6_fail else _enriched_t_e6.success,
                        )
                        _tcr_tasks_e6[-1] = _enriched_t_e6
                        task_result = _enriched_t_e6
                        # SPEC-014 REQ-4: record_task() 이후 task를 in-place로 수정했으므로
                        # generate_report() 캐시를 무효화해 stale한 리포트가 반환되지 않게 한다.
                        _invalidate_e6 = getattr(_m_e6, "invalidate_report_cache", None)
                        if callable(_invalidate_e6):
                            _invalidate_e6()
                except Exception as _e6_outer:
                    logger.debug("E6 post-record re-eval outer error (ignored): %s", _e6_outer)
                break  # 첫 번째 monitor에서만 처리

        # H1: LLM Judge back-propagation — 모니터가 judge 결과를 주입한 enriched TaskResult 가져오기
        # record_task() 내부에서 dataclasses.replace(task_result, llm_judge=result) 후 저장하므로
        # _record_to_monitors() 완료 후 monitor.tasks 에서 llm_judge가 채워진 버전을 조회한다.
        if _judge_will_be_active:
            _monitors_h1 = monitor if isinstance(monitor, list) else [monitor]
            for _m in _monitors_h1:
                try:
                    _tasks = getattr(_m, "tasks", None)
                    if _tasks:
                        for _t in reversed(_tasks):
                            if getattr(_t, "task_id", None) == task_id and getattr(_t, "llm_judge", None) is not None:
                                task_result = _t
                                break
                except Exception:
                    pass
                break  # 첫 번째 monitor에서 조회 후 종료

        if on_record is not None:
            try:
                _returned = on_record(task_result)
                # Gap H: on_record 가 TaskResult 를 반환하면 교체 (커스텀 오버라이드)
                if _returned is not None and hasattr(_returned, "task_id"):
                    task_result = _returned
                    # D2: on_record 가 반환한 TaskResult 의 점수를 [0,1] 범위로 재검증
                    _fields_to_clamp = ("completion_score", "accuracy_score")
                    _needs_clamp = any(
                        getattr(task_result, f, None) is not None
                        and not (0.0 <= getattr(task_result, f, 0.0) <= 1.0)
                        for f in _fields_to_clamp
                    )
                    if _needs_clamp:
                        import dataclasses as _dc
                        _clamped = {
                            f: max(0.0, min(1.0, getattr(task_result, f)))
                            for f in _fields_to_clamp
                            if getattr(task_result, f, None) is not None
                            and not (0.0 <= getattr(task_result, f, 0.0) <= 1.0)
                        }
                        task_result = _dc.replace(task_result, **_clamped)
            except Exception as cb_exc:
                logger.debug("on_record callback failed (ignored): %s", cb_exc)

        # D3: on_error 는 _record_to_monitors() 이후에 호출됨 — 태스크는 이미 기록 완료
        # Gap AK: on_error 콜백 — has_error 시에만 호출
        if on_error is not None and has_error:
            try:
                on_error(task_result)
            except Exception as e:
                logger.warning("on_error callback failed: %s", e)  # L3: warn not debug

        return task_result  # Gap AM: 호출자가 수집할 수 있도록 반환

    except Exception as exc:
        logger.debug(
            "_build_and_record failed (evaluation skipped; the wrapped call's result is fine): %s", exc
        )
        return None  # Gap AM


# ---------------------------------------------------------------------------
# H1: Agent eval parameter presets — 공통 파라미터 묶음
# ---------------------------------------------------------------------------

# SPEC-039 REQ-1: preset과 명시적 파라미터가 충돌할 때 "파이썬 기본값과 우연히 같은 값"을
# "미지정"으로 오인하지 않기 위한 sentinel. `sample_rate=1.0`처럼 명시적으로 전달한 값이
# 기본값과 같다는 이유로 preset에 조용히 덮어써지는 걸 막는다 — `is` 비교로만 판정한다.
_UNSET: Any = object()


def _resolve_preset_field(
    explicit: Any, unset: bool, preset_vals: dict[str, Any], key: str, default: Any
) -> Any:
    """SPEC-039 REQ-1: `explicit`이 실제로 호출자가 전달한 값이면(``unset=False``) 그 값을
    preset보다 항상 우선한다. `unset=True`(호출자가 아예 전달하지 않음)일 때만 preset 값을
    쓰고, preset에도 키가 없으면 `default`로 떨어진다."""
    if not unset:
        return explicit
    return preset_vals.get(key, default)


AGENT_EVAL_PRESETS: dict[str, dict[str, Any]] = {
    "production": {
        # E5: 프로덕션 환경 — 샘플링 10%, 타임아웃 30s, 50건마다 flush, 중복 task_id 차단
        "sample_rate": 0.1,
        "timeout": 30.0,
        "flush_every": 50,
        "allow_duplicate_task_ids": False,
        "enabled": True,
        "enable_anomaly_detection": True,  # 프로덕션에서 이상 감지 기본 활성화
        "enable_llm_judge": True,          # 프로덕션 품질 자동 채점 활성화
    },
    "development": {
        # E5: 개발 환경 — 전량 평가, 타임아웃 없음, 매 건 flush, LLM Judge 활성화
        "sample_rate": 1.0,
        "timeout": None,
        "flush_every": 1,
        "enabled": True,
        "enable_llm_judge": True,          # 개발 중 LLM Judge로 상세 품질 확인
        "auto_detect_framework": True,
    },
    "testing": {
        "sample_rate": 0.1,    # 테스트 환경에서도 샘플링으로 부하 감소
        "timeout": 60.0,
        "flush_every": 5,      # 잦은 flush로 진행 상황 추적
        "enabled": True,
    },
    "canary": {
        "sample_rate": 0.05,   # 카나리: 5% 샘플링 (기존 1%는 너무 낮음)
        "timeout": 30.0,
        "flush_every": 50,
        "enable_anomaly_detection": True,  # 카나리 배포 시 이상 감지 필수
        "enabled": True,
    },
    "performance": {
        # D3: 레이턴시/토큰 지표에 집중 — LLM Judge 끄고 가볍게
        "sample_rate": 1.0,
        "timeout": 10.0,   # 빠른 응답 기준
        "enabled": True,
        "enable_anomaly_detection": True,  # latency 이상 감지
        "flush_every": 20,
    },
    "security": {
        # D3: 보안 지표 전용 — 모든 security tracker 활성화
        "sample_rate": 1.0,
        "timeout": 30.0,
        "enabled": True,
    },
}
"""사전 정의된 agent_eval / batch_eval 파라미터 묶음 (H1).

각 preset은 특정 운영 환경에 맞는 기본값을 제공한다. 직접 지정한 파라미터가 preset보다 우선한다.

Example::

    @agent_eval(monitor, task_type="qa", preset="production")
    def my_agent(question: str, ground_truth: str = "") -> str: ...
"""


def register_preset(name: str, config: dict[str, Any]) -> None:
    """사용자 정의 preset을 AGENT_EVAL_PRESETS에 등록합니다 (항목 W).

    Args:
        name: preset 이름 (예: ``"myco_prod"``). 빈 문자열 불가.
        config: agent_eval 파라미터 딕셔너리.
            예: ``{"sample_rate": 0.5, "flush_every": 10}``

    Raises:
        ValueError: name이 빈 문자열이거나 config가 dict가 아닌 경우.

    Example::

        register_preset("myco_prod", {
            "sample_rate": 0.5,
            "enable_anomaly_detection": True,
            "flush_every": 10,
        })

        @agent_eval(monitor, task_type="qa", preset="myco_prod")
        def agent(question, ground_truth=""): ...
    """
    if not name or not isinstance(name, str):
        raise ValueError("register_preset: name must be a non-empty string")
    if not isinstance(config, dict):
        raise ValueError("register_preset: config must be a dict")
    if name in AGENT_EVAL_PRESETS:
        import warnings as _warnings_w
        _warnings_w.warn(
            f"register_preset: preset '{name}' already exists — overwriting.",
            UserWarning,
            stacklevel=2,
        )
    AGENT_EVAL_PRESETS[name] = config


# ---------------------------------------------------------------------------
# 동기 데코레이터
# ---------------------------------------------------------------------------


class _AgentEvalHandle:
    """agent_eval() 반환 객체 — 데코레이터와 컨텍스트 매니저 모두 지원.

    데코레이터 모드::

        @agent_eval(monitor, task_type="qa")
        def fn(question, ground_truth=""): ...

    컨텍스트 매니저 모드 (eval_context 대체)::

        with agent_eval(monitor, task_type="qa",
                        question="Q", ground_truth="A") as ctx:
            ctx.response = external_lib.call("Q")

        async with agent_eval(monitor, task_type="qa", question="Q") as ctx:
            ctx.response = await async_llm.call("Q")
    """

    def __init__(
        self,
        _decorator_fn: Callable,   # agent_eval 내부 decorator 함수
        _ctx_factory: Callable[[], eval_context],    # eval_context 생성용 팩토리 (callable)
    ) -> None:
        self._decorator_fn = _decorator_fn
        self._ctx_factory = _ctx_factory
        # context manager 모드에서 활성화되는 eval_context 인스턴스
        self._ctx_instance: eval_context | None = None

    # ── 데코레이터 모드 ──────────────────────────────────────────────────

    def __call__(self, func: Callable) -> Callable:
        """데코레이터로 사용: @agent_eval(monitor, ...)"""
        return self._decorator_fn(func)

    # ── 컨텍스트 매니저 모드 ─────────────────────────────────────────────

    def __enter__(self) -> eval_context:
        self._ctx_instance = self._ctx_factory()
        return self._ctx_instance.__enter__()

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        if self._ctx_instance is not None:
            return self._ctx_instance.__exit__(exc_type, exc_val, exc_tb)
        return False

    async def __aenter__(self) -> eval_context:
        self._ctx_instance = self._ctx_factory()
        return self._ctx_instance.__enter__()

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        if self._ctx_instance is not None:
            return self._ctx_instance.__exit__(exc_type, exc_val, exc_tb)
        return False


def agent_eval(
    monitor_or_fn: Any = None,
    task_type: Union[str, Any] = "qa",
    *,
    question_arg: str = "question",
    ground_truth_arg: str = "ground_truth",
    task_id_prefix: str = "task",
    context_arg: str | None = None,
    expected_tools_arg: str | None = None,
    expected_tools: list[str] | None = None,
    framework: Union[FrameworkLiteral, str] = "native",
    model_name: str = "",
    score_fn: Callable[[str, str], float] | None = None,
    completion_fn: Callable[[str, str], float] | None = None,
    task_id_fn: Callable | None = None,
    # SPEC-039 REQ-1: 기본값은 아래 docstring/Args에 문서화된 그대로다 — `_UNSET`은
    # "호출자가 이 인자를 아예 전달하지 않았다"를 preset/eval_config 자동 로드와
    # 구분하기 위한 내부 sentinel일 뿐, 함수 진입 직후 바로 실제 기본값으로 치환된다.
    sample_rate: float = _UNSET,  # 실제 기본값: 1.0
    on_record: Callable | None = None,
    on_error: Callable | None = None,
    timeout: float | None = _UNSET,  # 실제 기본값: None (무제한)
    enabled: bool = _UNSET,  # 실제 기본값: True
    alert_rules: list[SimpleTaskAlertRule] | None = None,
    flush_every: int | None = _UNSET,  # 실제 기본값: None
    # v0.8.1+: retry/llm_judge/security パラメータ묶음
    retry: RetryConfig | None = None,
    llm_judge: LLMJudgeConfig | None = None,
    security: SecurityConfig | None = None,
    # A9: custom_parser — framework adapter보다 낮은 우선순위로 EvalMetadata 생성
    custom_parser: Callable[[Any], EvalMetadata | None] | None = None,
    # H1: preset — 사전 정의된 파라미터 묶음 ("production" | "development" | "testing" | "canary")
    preset: str | None = None,
    # G4: 이 데코레이터에서만 hallucination detection 활성화 (monitor 전역 설정 우선)
    enable_hallucination_detection: bool = _UNSET,  # 실제 기본값: False
    # E2: RAG 단축 — context_arg + hallucination + task_type 자동 설정
    rag_mode: bool = False,
    enable_anomaly_detection: bool = _UNSET,  # 실제 기본값: False
    ttft_seconds: float | None = None,
    # S: alert 핸들러 예외 처리 모드 ("log" | "strict", 기본: "log")
    alert_error_mode: str = "log",
    # v0.9.0+: Phase 1 Harness Config
    instructions: InstructionConfig | None = None,
    loop_detection: LoopDetectionConfig | None = None,
    goal_alignment: GoalAlignmentConfig | None = None,
    reproducibility: ReproducibilityConfig | None = None,
    fault_tolerance: FaultToleranceConfig | None = None,
    plan_tracking: PlanConfig | None = None,
    # v0.9.1+: 신규 Harness Config
    sla: SLAConfig | None = None,
    threat_severity: ThreatSeverityConfig | None = None,
    efficiency: EfficiencyConfig | None = None,
    state_consistency: StateConsistencyConfig | None = None,
    deadlock: DeadlockConfig | None = None,
    observability: ObservabilityConfig | None = None,
    consensus: ConsensusConfig | None = None,
    # v0.9.2+: Phase 3 Harness Config
    scope: ScopeConfig | None = None,
    context_retention: ContextRetentionConfig | None = None,
    explainability: ExplainabilityConfig | None = None,
    subtask_tracking: SubtaskConfig | None = None,
    propagation: PropagationConfig | None = None,
    # v0.9.3+: Phase 4 Harness Config
    agent_role: AgentRoleConfig | None = None,
    graceful_degradation: GracefulDegradationConfig | None = None,
    compliance: ComplianceConfig | None = None,
    resource_budget: ResourceBudgetConfig | None = None,
    conflict_resolution: ConflictResolutionConfig | None = None,
    # v0.9.4+: Phase 5 Harness Config
    tool_parameter_safety: ToolParameterSafetyConfig | None = None,
    knowledge_retention: KnowledgeRetentionConfig | None = None,
    retry_consistency: RetryConsistencyConfig | None = None,
    error_diagnosis: ErrorDiagnosisConfig | None = None,
    # v0.9.5+: Phase 6 Harness Config
    idempotency: IdempotencyConfig | None = None,
    threat_response: ThreatResponseConfig | None = None,
    context_window: ContextWindowConfig | None = None,
    latency_attribution: LatencyAttributionConfig | None = None,
    # SPEC-043 REQ-5: thin fault-injection harness (Gate C/D scoring enrichment)
    fault_injection: Any = None,  # FaultInjectionConfig | None
    # SPEC-051: sibling harness — tampers a successful tool call's str result
    adversarial_injection: Any = None,  # AdversarialInjectionConfig | None
    # SPEC-053: scans the wrapped function's own final str return value (not a tool
    # call) right before it reaches the caller — block or redact.
    response_guard: Any = None,  # ResponseGuardConfig | None
) -> Any:
    """동기·비동기 에이전트 함수에 평가를 자동 적용하는 데코레이터 (sync/async 자동 감지).

    **Quick Start — 90% 사용 사례를 커버하는 핵심 5개 파라미터**::

        @agent_eval(
            monitor,                      # 1. PerformanceMonitor 인스턴스 (필수)
            task_type="qa",               # 2. 태스크 유형
            framework="langchain",        # 3. 프레임워크 식별자 (대시보드 분류)
            model_name="gpt-5-nano",     # 4. LLM 모델명 (Phoenix 차트)
            score_fn=custom_score,        # 5. 커스텀 정확도 함수 (없으면 자동 계산)
        )
        def agent(question, ground_truth=""): ...

        # RAG 에이전트 — 한 줄로 완성
        @agent_eval(monitor, rag_mode=True)
        def rag_agent(question, context="", ground_truth=""): ...

        # 프리셋 — production 환경 권장 설정 일괄 적용
        @agent_eval(monitor, preset="production")
        def agent(question, ground_truth=""): ...

        # 재시도 내장 — max_retries=3, 지수 백오프
        @agent_eval(monitor, task_type="qa", max_retries=3, delay=1.0, backoff=2.0)
        def fragile_agent(question, ground_truth=""): ...

    Args:
        monitor: 결과를 기록할 :class:`~agent_evaluator.PerformanceMonitor` 인스턴스.
        task_type: Task 유형. ``"qa"``, ``"coding"``, ``"information_retrieval"`` 등.
        question_arg: 질문을 담고 있는 파라미터 이름 (기본: ``"question"``).
            일치하는 이름이 없으면 첫 번째 positional 인자를 사용한다.
        ground_truth_arg: 정답 파라미터 이름 (기본: ``"ground_truth"``).
        task_id_prefix: 자동 생성 task_id 의 접두어 (기본: ``"task"``).
        context_arg: RAG context 파라미터 이름. 지정하면 HallucinationDetector 에 전달.
        expected_tools_arg: expected_tools 파라미터 이름.
            지정하면 ToolSelectionTracker 의 F1 계산에 사용된다.
        framework: 프레임워크 식별자 (기본: ``"native"``).
            ``"langchain"``, ``"langgraph"``, ``"crewai"``, ``"autogen"`` 등.
            대시보드 프레임워크 분포 차트에 반영된다.
        model_name: 이 태스크에서 사용한 LLM 모델명.
            Phoenix "Top models" 차트에 표시된다.
        score_fn: 커스텀 accuracy 계산 함수 ``(response: str, ground_truth: str) -> float``.
            반환값은 ``[0.0, 1.0]`` 으로 클램핑된다.
            ``EvalMetadata.accuracy_score`` 보다 낮은 우선순위를 가진다.
        completion_fn: 커스텀 completion 계산 함수 ``(response: str, ground_truth: str) -> float``.
        task_id_fn: task_id 생성 함수 ``(args: tuple, kwargs: dict) -> str``.
            ``None`` 이면 ``{prefix}_{uuid8}`` 로 자동 생성한다.
        sample_rate: 평가 실행 비율 ``[0.0, 1.0]`` (기본: ``1.0`` = 항상 평가).
            ``0.1`` 이면 호출의 10%만 평가하고 나머지는 함수만 실행한다.
        on_record: 평가 기록 후 호출되는 콜백 함수 ``(task_result: TaskResult) -> None``.
            임계값 알림, DB 저장, 커스텀 메트릭 등 사이드이펙트에 활용한다.
            콜백 예외는 무시된다.
        timeout: 함수 실행 최대 허용 시간(초). ``None`` 이면 무제한.
            초과 시 ``TimeoutError`` 가 발생하며 ``has_error=True`` 로 기록된다.
            sync 함수는 ``ThreadPoolExecutor`` 를 사용하므로 GIL 종속 연산에는 효과 없음.
            스트리밍 generator 함수에는 적용되지 않는다.
        enabled: ``False`` 이면 데코레이터를 우회하고 원본 함수만 실행한다.

    Returns:
        데코레이터 함수.

    Examples::

        # 기본 QA
        @agent_eval(monitor, task_type="qa")
        def qa_agent(question: str, ground_truth: str = "") -> str:
            return llm.predict(question)

        # Tool Selection F1 활성화 + 프레임워크 지정
        @agent_eval(monitor, task_type="tool_use",
                    expected_tools_arg="expected", framework="langchain")
        def tool_agent(question, expected=None, ground_truth=""):
            return executor.invoke({"input": question})

        # EvalMetadata 튜플 반환으로 내부 재시도 횟수 기록
        @agent_eval(monitor, task_type="qa")
        def retry_agent(question, ground_truth=""):
            for n in range(1, 4):
                try:
                    resp = llm.predict(question)
                    return resp, EvalMetadata(attempts=n)
                except Exception:
                    if n == 3: raise

        # 커스텀 점수 함수
        @agent_eval(monitor, task_type="code_generation",
                    score_fn=lambda r, gt: rouge_score(r, gt))
        def code_agent(question, ground_truth=""):
            return llm.predict(question)

        # 스레드 로컬 컨텍스트로 메타데이터 주입 (반환값 타입 변경 불필요)
        @agent_eval(monitor, task_type="tool_use")
        def lc_agent(question, ground_truth=""):
            result = executor.invoke({"input": question})
            ctx = get_eval_ctx()
            if ctx:
                ctx.framework = "langchain"
                ctx.chain_steps = parse_steps(result)
            return result["output"]
    """
    # SPEC-039 REQ-1: 호출자가 실제로 이 값들을 전달했는지 여부를 sentinel(`_UNSET`)로
    # 기록해둔다 — 이후 eval_config 파일 자동 로드 블록과 preset 블록 둘 다 "값이 SDK
    # 기본값과 같음"이 아니라 "호출자가 실제로 안 넘겼음"으로 override 여부를 판정하게 한다.
    # `sample_rate=1.0`처럼 기본값과 우연히 같은 명시적 값이 preset/config에 조용히
    # 덮어써지던 버그(및 eval_config 경로의 동일 버그)를 여기서 함께 해소한다.
    _explicit_sample_rate = sample_rate is not _UNSET
    _explicit_timeout = timeout is not _UNSET
    _explicit_flush_every = flush_every is not _UNSET
    _explicit_enabled = enabled is not _UNSET
    _explicit_enable_anomaly = enable_anomaly_detection is not _UNSET
    _explicit_enable_hallucination = enable_hallucination_detection is not _UNSET
    if sample_rate is _UNSET:
        sample_rate = 1.0
    if timeout is _UNSET:
        timeout = None
    if flush_every is _UNSET:
        flush_every = None
    if enabled is _UNSET:
        enabled = True
    if enable_anomaly_detection is _UNSET:
        enable_anomaly_detection = False
    if enable_hallucination_detection is _UNSET:
        enable_hallucination_detection = False

    # ── Phase 1: Config-based zero-param decorator support ─────────────────
    # Usage modes:
    #   @agent_eval                    → monitor_or_fn is the function (bare decorator)
    #   @agent_eval()                  → monitor_or_fn is None
    #   @agent_eval(profile="rag")     → monitor_or_fn is None
    #   @agent_eval(monitor, ...)      → monitor_or_fn is PerformanceMonitor (backward compat)
    _bare_fn = None
    if callable(monitor_or_fn) and not hasattr(monitor_or_fn, "record_task"):
        # Bare @agent_eval: monitor_or_fn is the decorated function itself
        _bare_fn = monitor_or_fn
        monitor_or_fn = None

    if monitor_or_fn is None:
        # No explicit monitor: load from config file + monitor registry
        try:
            # `.eval_config` is an optional, not-yet-shipped module (see the NOTE further
            # down). Load it dynamically so neither mypy nor Pylance flags a static import
            # of a module that doesn't exist — the except below still handles its absence.
            import importlib

            _eval_config = importlib.import_module(".eval_config", __package__)
            _cfg = _eval_config.get_active_config()
            monitor = _eval_config.get_or_create_monitor(config=_cfg)
            # Apply config values conservatively: only when param is still at its SDK default
            if task_type == "qa":
                task_type = _cfg.task_type
            if framework == "native":
                framework = _cfg.framework
            if model_name == "":
                model_name = _cfg.model_name
            if not _explicit_sample_rate:
                sample_rate = _cfg.sample_rate
            if not rag_mode:
                rag_mode = getattr(_cfg, "rag_mode", False)
            if not _explicit_enable_hallucination:
                enable_hallucination_detection = getattr(_cfg, "enable_hallucination", False) or getattr(_cfg, "enable_hallucination_detection", False)
            if llm_judge is None:
                _judge_cfg = getattr(_cfg, "judge", None)
                if _judge_cfg is not None and getattr(_judge_cfg, "enabled", False):
                    llm_judge = LLMJudgeConfig(
                        model=getattr(_judge_cfg, "model", None),
                        criteria=getattr(_judge_cfg, "criteria", None),
                    )
            if not _explicit_enable_anomaly:
                enable_anomaly_detection = getattr(_cfg, "enable_anomaly_detection", False) or getattr(getattr(_cfg, "anomaly", None), "enabled", False)
            if not _explicit_flush_every:
                flush_every = getattr(_cfg, "flush_every", None)
            if retry is None:
                _max_r = getattr(_cfg, "max_retries", 1)
                if _max_r > 1:
                    retry = RetryConfig(max=_max_r)
        except Exception:
            monitor = None
    else:
        monitor = monitor_or_fn
    # NOTE: .eval_config 모듈이 현재 존재하지 않아(위 import는 항상 ImportError로
    # except에 빠짐) monitor 없이 호출하는 경로(@agent_eval() 등)는 여기서 monitor=None
    # 으로 귀결된다. 이 세션에서는 타입 표기만 정리하고 런타임 가드는 추가하지 않았다 —
    # 아래 cast는 하위 _build_and_record() 등이 기대하는 타입을 명시할 뿐, monitor가
    # 실제로 None일 가능성 자체를 없애지는 않는다.
    monitor = cast("Union[PerformanceMonitor, list[PerformanceMonitor]]", monitor)
    # ── End Phase 1 ─────────────────────────────────────────────────────────

    # E2: rag_mode — context_arg + hallucination + task_type 자동 설정
    if rag_mode:
        if context_arg is None:
            context_arg = "context"
        enable_hallucination_detection = True
        if task_type == "qa":
            task_type = "information_retrieval"

    # H1: preset — 사전 정의된 파라미터 묶음 적용 (명시적 파라미터가 preset보다 우선)
    _preset_vals: dict[str, Any] = {}
    if preset is not None:
        if preset in AGENT_EVAL_PRESETS:
            _preset_vals = AGENT_EVAL_PRESETS[preset]
        else:
            import warnings
            _valid_presets = list(AGENT_EVAL_PRESETS.keys())
            warnings.warn(
                f"Unknown preset: '{preset}'.\n"
                f"  available presets: {_valid_presets}\n"
                f"  example: @agent_eval(monitor, preset='production')",
                UserWarning,
                stacklevel=2,
            )
    # SPEC-039 REQ-1: preset 값 적용 — "호출자가 명시적으로 전달했는가"로만 판정한다
    # (더 이상 "현재 값이 SDK 기본값과 같은가"로 오판하지 않음 — eval_config 블록이
    # 이미 값을 바꿔놨을 수 있으므로 함수 진입 시점에 캡처해둔 _explicit_* 플래그를 쓴다).
    _effective_sample_rate = _resolve_preset_field(
        sample_rate, not _explicit_sample_rate, _preset_vals, "sample_rate", sample_rate
    )
    _effective_timeout = _resolve_preset_field(
        timeout, not _explicit_timeout, _preset_vals, "timeout", timeout
    )
    _effective_flush_every = _resolve_preset_field(
        flush_every, not _explicit_flush_every, _preset_vals, "flush_every", flush_every
    )
    _effective_enabled = _resolve_preset_field(
        enabled, not _explicit_enabled, _preset_vals, "enabled", enabled
    )
    _effective_enable_anomaly = _resolve_preset_field(
        enable_anomaly_detection, not _explicit_enable_anomaly, _preset_vals,
        "enable_anomaly_detection", enable_anomaly_detection
    )
    _effective_enable_hallucination = _resolve_preset_field(
        enable_hallucination_detection, not _explicit_enable_hallucination, _preset_vals,
        "enable_hallucination",
        _preset_vals.get("enable_hallucination_detection", enable_hallucination_detection),
    )

    # v0.8.2+: resolve llm_judge config → internal variables for _build_and_record
    if llm_judge is not None:
        _effective_enable_llm_judge = True
        _effective_judge_model = llm_judge.model
        _effective_judge_criteria = llm_judge.criteria
        _effective_judge_sample_rate = llm_judge.sample_rate
        _effective_judge_escalation_model = llm_judge.escalation_model
        _effective_judge_escalation_threshold = llm_judge.escalation_threshold
        _effective_judge_budget_per_day = llm_judge.budget_per_day
        _effective_judge_budget_storage_path = llm_judge.budget_storage_path
        _effective_judge_max_context_chars = llm_judge.max_context_chars
        _effective_judge_seed = llm_judge.seed
        _effective_judge_transport = llm_judge.transport() or None
    else:
        _effective_enable_llm_judge = bool(_preset_vals.get("enable_llm_judge", False))
        _effective_judge_model = _preset_vals.get("judge_model", None)
        _effective_judge_criteria = _preset_vals.get("judge_criteria", None)
        _effective_judge_sample_rate = None
        _effective_judge_escalation_model = None
        _effective_judge_escalation_threshold = 2.5
        _effective_judge_budget_per_day = None
        _effective_judge_budget_storage_path = None
        _effective_judge_max_context_chars = 4000
        _effective_judge_seed = None
        _effective_judge_transport = None

    # v0.8.3+: resolve security config → internal variables for _build_and_record
    if security is not None:
        _effective_security_mode = True
        _effective_allowed_tools = security.allowed_tools
        _effective_restricted_tools = security.restricted_tools
        _effective_security_sample_rate: float | None = getattr(security, "sample_rate", None)
        if _effective_security_sample_rate == 1.0:
            _effective_security_sample_rate = None  # 기본값이면 주입 불필요
    else:
        _effective_security_mode = False
        _effective_allowed_tools = None
        _effective_restricted_tools = None
        _effective_security_sample_rate = None

    # H1: 계산된 effective 값을 원본 변수에 재할당
    # SPEC-039 REQ-1: sample_rate도 함께 재할당 — 이전에는 _effective_sample_rate가
    # 계산만 되고 실제 샘플링 게이트(`if sample_rate < 1.0 and ...`)에는 전혀 반영되지
    # 않는 죽은 변수였다(preset의 sample_rate가 한 번도 실제로 적용된 적이 없었음).
    sample_rate = _effective_sample_rate
    flush_every = _effective_flush_every
    enabled = _effective_enabled

    # v0.8.1+: resolve retry config → internal retry variables
    if retry is not None:
        _n_tries = max(1, retry.max)
        _retry_on = retry.on if retry.on else (Exception,)
        _retry_delay = retry.delay
        _retry_backoff = retry.backoff
        _retry_jitter_type = retry.jitter_type
        _retry_max_delay = retry.max_delay
        _retry_should_retry = retry.should_retry
        _retry_on_retry = retry.on_retry
    else:
        _n_tries = 1
        _retry_on = (Exception,)
        _retry_delay = 0.0
        _retry_backoff = 1.0
        _retry_jitter_type = "full"
        _retry_max_delay = 60.0
        _retry_should_retry = None
        _retry_on_retry = None

    # 데코레이터 수준의 static expected_tools 를 closure 변수로 캡처한다.
    _static_expected_tools: list[str] | None = expected_tools

    def decorator(func: Callable) -> Callable:
        if not enabled:
            return func

        sig = inspect.signature(func)

        # Task 4: task_type 정규화 (Enum → str)
        _task_type_str = _normalize_task_type(task_type)

        # Task 5: alert_rules → on_record 통합
        # 실행 순서: alert_rules 평가 → on_record 콜백 (항목 A)
        _effective_on_record = on_record
        if alert_rules:
            _effective_on_record = _make_alert_on_record(alert_rules, on_record, alert_error_mode)

        # Task 2: flush_every 카운터 (thread-safe)
        _flush_counter: list[int] = [0]
        _flush_lock = threading.Lock()

        def _maybe_flush(task_result: Any) -> None:
            if flush_every is None or flush_every <= 0:
                return
            with _flush_lock:
                _flush_counter[0] += 1
                if _flush_counter[0] % flush_every == 0:
                    try:
                        _mon = monitor if not isinstance(monitor, list) else monitor[0]
                        _mon.save_to_file("auto_save")
                        logger.debug("flush_every=%d condition met — saving 'auto_save'", flush_every)
                    except Exception as _fe:
                        _flush_counter[0] -= 1  # M6: roll back counter so next call retries
                        logger.debug("flush_every save failed (ignored): %s", _fe)

        # on_record에 _maybe_flush 연결 (Gap H: 반환값 보존)
        _orig_on_record = _effective_on_record
        def _combined_on_record(task_result: Any) -> Any:
            _ret = None
            if _orig_on_record is not None:
                try:
                    _ret = _orig_on_record(task_result)
                except Exception as e:
                    logger.debug("on_record failed (ignored): %s", e)
            _maybe_flush(task_result)
            return _ret  # Gap H: 반환값 전달 → _build_and_record 에서 교체 여부 판단
        _effective_on_record = _combined_on_record

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            if sample_rate < 1.0 and random.random() > sample_rate:
                return func(*args, **kwargs)

            # 항목 F: 이중 데코레이터 스택 감지 — 이미 agent_eval 내부에서 호출 시 경고
            if _eval_active.get(False):
                import warnings as _warnings_f
                _warnings_f.warn(
                    "agent_eval: already called inside an evaluation decorator. "
                    "Double decorators (e.g. @langchain_eval + @agent_eval) can record a task twice.",
                    UserWarning,
                    stacklevel=3,
                )
            _eval_active_token = _eval_active.set(True)
            # M2: 중첩 깊이 추적 — ContextVar Token 기반으로 finally에서 복원
            _nest_depth_token = _NEST_DEPTH.set(_NEST_DEPTH.get() + 1)
            _current_depth = _NEST_DEPTH.get()
            if _current_depth > MAX_NESTING_DEPTH:
                import warnings as _warnings_m2
                _warnings_m2.warn(
                    f"agent_eval nesting depth {_current_depth} exceeds MAX_NESTING_DEPTH={MAX_NESTING_DEPTH}. "
                    "Check for recursion or excessive decorator nesting.",
                    ResourceWarning,
                    stacklevel=3,
                )

            question, ground_truth, context, expected_tools = _resolve_args(
                sig, args, kwargs,
                question_arg, ground_truth_arg, context_arg, expected_tools_arg,
                fallback_expected_tools=_static_expected_tools,
            )
            # task_id_fn > auto
            task_id: str | None = (
                task_id_fn(args, kwargs)
                if task_id_fn is not None
                else f"{task_id_prefix}_{uuid.uuid4().hex[:8]}"
            )

            start = time.perf_counter()
            has_error = False
            error_msg: str | None = None
            raw: Any = None          # 함수 반환값 전체 (EvalMetadata 포함 가능)
            caller_result: Any = None  # 호출자에게 반환할 값 (EvalMetadata 제거)
            eval_ctx, _ctx_token = _push_ctx()
            _fi_token = _enter_fault_injection(fault_injection)  # SPEC-043 REQ-5
            _adv_token = _enter_adversarial_injection(adversarial_injection)  # SPEC-051
            _attempt = 0
            _errors: list[str] = []
            _wait = _retry_delay

            # StateConsistencyConfig: 실행 전 상태 스냅샷
            _state_before: dict[str, Any] | None = None
            _state_after: dict[str, Any] | None = None
            _state_fn = getattr(state_consistency, "state_fn", None) if state_consistency is not None else None
            if _state_fn is not None:
                try:
                    _state_before = _state_fn()
                except Exception as _se:
                    logger.debug("StateConsistencyConfig state_fn (before) failed (ignored): %s", _se)
            # ReproducibilityConfig: 응답 목록 (추가 실행 후 채움)
            _repro_responses: list[str] | None = None

            try:
                while _attempt < _n_tries:
                    _attempt += 1
                    try:
                        if _effective_timeout is not None:
                            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as _ex:
                                try:
                                    raw = _ex.submit(func, *args, **kwargs).result(timeout=_effective_timeout)
                                except concurrent.futures.TimeoutError:
                                    raise TimeoutError(f"exceeded {_effective_timeout}s")
                        else:
                            raw = func(*args, **kwargs)
                        break  # 성공 — retry 루프 탈출
                    except Exception as _exc:
                        # 재시도 없는 경우 또는 retry_on에 해당하지 않으면 즉시 전파
                        if _n_tries == 1 or not isinstance(_exc, _retry_on):
                            has_error = True
                            error_msg = str(_exc)
                            raise
                        _errors.append(str(_exc))
                        # should_retry 콜백 — False 반환 시 즉시 중단
                        if _retry_should_retry is not None:
                            try:
                                if not _retry_should_retry(_exc):
                                    has_error = True
                                    error_msg = str(_exc)
                                    raise
                            except Exception as _sre:
                                if not isinstance(_sre, _retry_on):
                                    pass
                        if _retry_on_retry is not None:
                            try:
                                _retry_on_retry(_attempt, str(_exc))
                            except Exception:
                                pass
                        if _attempt >= _n_tries:
                            has_error = True
                            error_msg = _errors[-1]
                            raise
                        # 지수 백오프 + jitter
                        if _wait > 0 or _retry_jitter_type in ("full", "decorrelated"):
                            _base = _retry_delay * (_retry_backoff ** (_attempt - 1))
                            if _retry_jitter_type == "decorrelated":
                                _actual = min(_retry_max_delay, random.uniform(_retry_delay, max(_retry_delay, _wait * 3)))
                            elif _retry_jitter_type == "none":
                                _actual = _wait
                            else:  # "full"
                                _actual = random.uniform(0.0, _base) if _retry_jitter_type == "full" else _wait
                            if _actual > 0:
                                time.sleep(_actual)
                        _wait = _wait * _retry_backoff
                caller_result, _ = _split_raw(raw)  # EvalMetadata 분리
                # StateConsistencyConfig: 실행 후 상태 스냅샷
                if _state_fn is not None and _state_before is not None:
                    try:
                        _state_after = _state_fn()
                    except Exception as _se:
                        logger.debug("StateConsistencyConfig state_fn (after) failed (ignored): %s", _se)
                # ReproducibilityConfig: 추가 실행 수집
                if reproducibility is not None and not has_error:
                    _repro_responses = [str(caller_result) if caller_result is not None else ""]
                    if not getattr(reproducibility, "skip_side_effects", False):
                        _extra_runs = max(0, getattr(reproducibility, "runs", 3) - 1)
                        for _ in range(_extra_runs):
                            try:
                                _ex_raw = func(*args, **kwargs)
                                _ex_resp, _ = _split_raw(_ex_raw)
                                _repro_responses.append(str(_ex_resp) if _ex_resp is not None else "")
                            except Exception as _re:
                                logger.debug("reproducibility extra run failed (ignored): %s", _re)
                                _repro_responses.append("")
                    # skip_side_effects=True: 추가 실행 skip → run_count=1, score=1.0 반환
                if response_guard is not None:
                    try:
                        caller_result = _apply_response_guard(
                            task_id, caller_result, response_guard
                        )
                    except Exception as _rg_exc:
                        # SPEC-053: only a deliberate action="block" hit reaches here —
                        # _apply_response_guard() itself fails open on any internal error.
                        has_error = True
                        error_msg = str(_rg_exc)
                        raise
                return caller_result
            except Exception:
                raise
            finally:
                elapsed = time.perf_counter() - start
                _pop_ctx(_ctx_token)
                _exit_fault_injection(_fi_token)  # SPEC-043 REQ-5
                _exit_adversarial_injection(_adv_token)  # SPEC-051
                _eval_active.reset(_eval_active_token)  # 항목 F: 이중 감지 토큰 복원
                try:
                    _NEST_DEPTH.reset(_nest_depth_token)  # M2: 중첩 깊이 복원
                except Exception:
                    pass
                # 재시도 데이터를 eval_ctx에 주입 (attempts, errors)
                if eval_ctx is not None and _n_tries > 1:
                    eval_ctx.attempts = _attempt
                    if _errors:
                        eval_ctx.errors = _errors
                # ContextRetentionConfig.context_arg override
                _cr_context_text = context
                if context_retention is not None:
                    _cr_cfg_arg = getattr(context_retention, "context_arg", None) or context_arg
                    if _cr_cfg_arg and _cr_cfg_arg != context_arg:
                        try:
                            _cr_bound = sig.bind(*args, **kwargs)
                            _cr_bound.apply_defaults()
                            _cr_context_text = str(_cr_bound.arguments.get(_cr_cfg_arg, context or ""))
                        except Exception:
                            pass
                _build_and_record(
                        monitor,
                        task_type=_task_type_str,
                        task_id=task_id,
                        question=question,
                        ground_truth=ground_truth,
                        context=context,
                        expected_tools_from_arg=expected_tools,
                        elapsed=elapsed,
                        raw=raw,
                        has_error=has_error,
                        error_msg=error_msg,
                        model_name=model_name,
                        framework=framework,
                        score_fn=score_fn,
                        completion_fn=completion_fn,
                        eval_ctx=eval_ctx,
                        on_record=_effective_on_record,
                        on_error=on_error,
                        custom_parser=custom_parser,
                        auto_detect_framework=True,
                        enable_hallucination=_effective_enable_hallucination,
                        enable_llm_judge=_effective_enable_llm_judge,
                        judge_model=_effective_judge_model,
                        judge_criteria=_effective_judge_criteria,
                        judge_sample_rate=_effective_judge_sample_rate,
                        judge_escalation_model=_effective_judge_escalation_model,
                        judge_escalation_threshold=_effective_judge_escalation_threshold,
                        judge_budget_per_day=_effective_judge_budget_per_day,
                        judge_budget_storage_path=_effective_judge_budget_storage_path,
                        judge_max_context_chars=_effective_judge_max_context_chars,
                        judge_seed=_effective_judge_seed,
                        judge_transport=_effective_judge_transport,
                        security_mode=_effective_security_mode,
                        allowed_tools=_effective_allowed_tools,
                        restricted_tools=_effective_restricted_tools,
                        security_sample_rate=_effective_security_sample_rate,
                        enable_anomaly_detection=_effective_enable_anomaly,
                        allow_duplicate_task_ids=True,
                        instructions=instructions,
                        loop_detection=loop_detection,
                        goal_alignment=goal_alignment,
                        reproducibility=reproducibility,
                        reproducibility_responses=_repro_responses,
                        fault_tolerance=fault_tolerance,
                        fault_injection=fault_injection,
                        adversarial_injection=adversarial_injection,
                        response_guard=response_guard,
                        plan_tracking=plan_tracking,
                        sla=sla,
                        threat_severity=threat_severity,
                        efficiency=efficiency,
                        state_consistency_before=_state_before,
                        state_consistency_after=_state_after,
                        state_consistency=state_consistency,
                        deadlock=deadlock,
                        observability=observability,
                        consensus=consensus,
                        scope=scope,
                        context_retention=context_retention,
                        explainability=explainability,
                        subtask_tracking=subtask_tracking,
                        propagation=propagation,
                        context_retention_text=_cr_context_text if context_retention is not None else None,
                        agent_role=agent_role,
                        graceful_degradation=graceful_degradation,
                        compliance=compliance,
                        resource_budget=resource_budget,
                        conflict_resolution=conflict_resolution,
                        tool_parameter_safety=tool_parameter_safety,
                        knowledge_retention=knowledge_retention,
                        retry_consistency=retry_consistency,
                        error_diagnosis=error_diagnosis,
                        idempotency=idempotency,
                        threat_response=threat_response,
                        context_window=context_window,
                        latency_attribution=latency_attribution,
                )
                # M3: ttft_seconds 외부 주입 — 데코레이터 모드에서 track_ttft() 호출
                if ttft_seconds is not None:
                    _monitors_ttft = monitor if isinstance(monitor, list) else [monitor]
                    for _m_ttft in _monitors_ttft:
                        _lt = getattr(_m_ttft, "latency_tracker", None)
                        if _lt is not None and hasattr(_lt, "track_ttft"):
                            try:
                                _lt.track_ttft(task_id, ttft_seconds,
                                               task_type=_task_type_str)
                            except Exception as _ttft_e:
                                logger.debug("ttft track_ttft failed (ignored): %s", _ttft_e)
                            break

        @functools.wraps(func)
        async def async_wrapper(*args, **kwargs):
            if sample_rate < 1.0 and random.random() > sample_rate:
                return await func(*args, **kwargs)

            question, ground_truth, context, expected_tools = _resolve_args(
                sig, args, kwargs,
                question_arg, ground_truth_arg, context_arg, expected_tools_arg,
                fallback_expected_tools=_static_expected_tools,
            )
            # task_id_fn > auto
            task_id: str | None = (
                task_id_fn(args, kwargs)
                if task_id_fn is not None
                else f"{task_id_prefix}_{uuid.uuid4().hex[:8]}"
            )

            start = time.perf_counter()
            has_error = False
            error_msg: str | None = None
            raw: Any = None
            eval_ctx, _ctx_token = _push_ctx()
            _fi_token = _enter_fault_injection(fault_injection)  # SPEC-043 REQ-5
            _adv_token = _enter_adversarial_injection(adversarial_injection)  # SPEC-051
            # H1: track _eval_active and _NEST_DEPTH for async wrapper (same as gen/agen wrappers)
            _async_eval_active_token = _eval_active.set(True)
            _async_nest_depth_token = _NEST_DEPTH.set(_NEST_DEPTH.get() + 1)
            _attempt = 0
            _errors: list[str] = []
            _wait = _retry_delay
            # SPEC-006 REQ-3: 이 호출에서 억제된 judge 대상을 _build_and_record가 적재하는 리스트
            _async_judge_targets: list[Any] = []

            # StateConsistencyConfig: 실행 전 상태 스냅샷 (async)
            _async_state_before: dict[str, Any] | None = None
            _async_state_after: dict[str, Any] | None = None
            _async_state_fn = getattr(state_consistency, "state_fn", None) if state_consistency is not None else None
            if _async_state_fn is not None:
                try:
                    _async_state_before = _async_state_fn()
                except Exception as _se:
                    logger.debug("StateConsistencyConfig state_fn async (before) failed (ignored): %s", _se)
            # SPEC-039 REQ-2: ReproducibilityConfig: 응답 목록 (추가 실행 후 채움) — sync
            # wrapper와 동일한 필드. 이전에는 async에 이 로직이 아예 없어
            # reproducibility_responses=None이 하드코딩돼 있었고 async 에이전트에서
            # Gate C avg_reproducibility가 항상 조용히 None이었다.
            _repro_responses: list[str] | None = None

            try:
                while _attempt < _n_tries:
                    _attempt += 1
                    try:
                        if _effective_timeout is not None:
                            raw = await asyncio.wait_for(func(*args, **kwargs), timeout=_effective_timeout)
                        else:
                            raw = await func(*args, **kwargs)
                        break  # 성공
                    except Exception as _exc:
                        if _n_tries == 1 or not isinstance(_exc, _retry_on):
                            has_error = True
                            error_msg = str(_exc)
                            raise
                        _errors.append(str(_exc))
                        if _retry_should_retry is not None:
                            try:
                                if not _retry_should_retry(_exc):
                                    has_error = True
                                    error_msg = str(_exc)
                                    raise
                            except Exception as _sre:
                                if not isinstance(_sre, _retry_on):
                                    pass
                        if _retry_on_retry is not None:
                            try:
                                _retry_on_retry(_attempt, str(_exc))
                            except Exception:
                                pass
                        if _attempt >= _n_tries:
                            has_error = True
                            error_msg = _errors[-1]
                            raise
                        if _wait > 0 or _retry_jitter_type in ("full", "decorrelated"):
                            _base = _retry_delay * (_retry_backoff ** (_attempt - 1))
                            if _retry_jitter_type == "decorrelated":
                                _actual = min(_retry_max_delay, random.uniform(_retry_delay, max(_retry_delay, _wait * 3)))
                            elif _retry_jitter_type == "none":
                                _actual = _wait
                            else:
                                _actual = random.uniform(0.0, _base) if _retry_jitter_type == "full" else _wait
                            if _actual > 0:
                                await asyncio.sleep(_actual)
                        _wait = _wait * _retry_backoff
                caller_result, _ = _split_raw(raw)
                # StateConsistencyConfig: 실행 후 상태 스냅샷 (async)
                if _async_state_fn is not None and _async_state_before is not None:
                    try:
                        _async_state_after = _async_state_fn()
                    except Exception as _se:
                        logger.debug("StateConsistencyConfig state_fn async (after) failed (ignored): %s", _se)
                # SPEC-039 REQ-2: ReproducibilityConfig: 추가 실행 수집 (async) — sync
                # wrapper(위 `caller_result, _ = _split_raw(raw)  # EvalMetadata 분리` 직후)와
                # 동일한 로직, `func(*args, **kwargs)` 대신 `await func(*args, **kwargs)`만 다르다.
                if reproducibility is not None and not has_error:
                    _repro_responses = [str(caller_result) if caller_result is not None else ""]
                    if not getattr(reproducibility, "skip_side_effects", False):
                        _extra_runs = max(0, getattr(reproducibility, "runs", 3) - 1)
                        for _ in range(_extra_runs):
                            try:
                                _ex_raw = await func(*args, **kwargs)
                                _ex_resp, _ = _split_raw(_ex_raw)
                                _repro_responses.append(
                                    str(_ex_resp) if _ex_resp is not None else ""
                                )
                            except Exception as _re:
                                logger.debug(
                                    "reproducibility extra run failed (async, ignored): %s", _re
                                )
                                _repro_responses.append("")
                    # skip_side_effects=True: 추가 실행 skip → run_count=1, score=1.0 반환
                if response_guard is not None:
                    try:
                        caller_result = _apply_response_guard(
                            task_id, caller_result, response_guard
                        )
                    except Exception as _rg_exc:
                        # SPEC-053: only a deliberate action="block" hit reaches here —
                        # _apply_response_guard() itself fails open on any internal error.
                        has_error = True
                        error_msg = str(_rg_exc)
                        raise
                return caller_result
            except Exception:
                raise
            finally:
                elapsed = time.perf_counter() - start
                _pop_ctx(_ctx_token)
                _exit_fault_injection(_fi_token)  # SPEC-043 REQ-5 — was missing on this path
                _exit_adversarial_injection(_adv_token)  # SPEC-051
                # H1: restore ContextVar tokens set at async_wrapper entry
                try: _eval_active.reset(_async_eval_active_token)
                except Exception: pass
                try: _NEST_DEPTH.reset(_async_nest_depth_token)
                except Exception: pass
                if eval_ctx is not None and _n_tries > 1:
                    eval_ctx.attempts = _attempt
                    if _errors:
                        eval_ctx.errors = _errors
                # ContextRetentionConfig.context_arg override (async)
                _cr_context_text = context
                if context_retention is not None:
                    _cr_cfg_arg = getattr(context_retention, "context_arg", None) or context_arg
                    if _cr_cfg_arg and _cr_cfg_arg != context_arg:
                        try:
                            _cr_bound = sig.bind(*args, **kwargs)
                            _cr_bound.apply_defaults()
                            _cr_context_text = str(_cr_bound.arguments.get(_cr_cfg_arg, context or ""))
                        except Exception:
                            pass
                _build_and_record(
                        monitor,
                        task_type=_task_type_str,
                        task_id=task_id,
                        question=question,
                        ground_truth=ground_truth,
                        context=context,
                        expected_tools_from_arg=expected_tools,
                        elapsed=elapsed,
                        raw=raw,
                        has_error=has_error,
                        error_msg=error_msg,
                        model_name=model_name,
                        framework=framework,
                        score_fn=score_fn,
                        completion_fn=completion_fn,
                        eval_ctx=eval_ctx,
                        on_record=_effective_on_record,
                        on_error=on_error,
                        custom_parser=custom_parser,
                        auto_detect_framework=True,
                        enable_hallucination=_effective_enable_hallucination,
                        enable_llm_judge=_effective_enable_llm_judge,
                        judge_model=_effective_judge_model,
                        judge_criteria=_effective_judge_criteria,
                        judge_sample_rate=_effective_judge_sample_rate,
                        judge_escalation_model=_effective_judge_escalation_model,
                        judge_escalation_threshold=_effective_judge_escalation_threshold,
                        judge_budget_per_day=_effective_judge_budget_per_day,
                        judge_budget_storage_path=_effective_judge_budget_storage_path,
                        judge_max_context_chars=_effective_judge_max_context_chars,
                        judge_seed=_effective_judge_seed,
                        judge_transport=_effective_judge_transport,
                        security_mode=_effective_security_mode,
                        allowed_tools=_effective_allowed_tools,
                        restricted_tools=_effective_restricted_tools,
                        security_sample_rate=_effective_security_sample_rate,
                        enable_anomaly_detection=_effective_enable_anomaly,
                        allow_duplicate_task_ids=True,
                        instructions=instructions,
                        loop_detection=loop_detection,
                        goal_alignment=goal_alignment,
                        reproducibility=reproducibility,
                        # SPEC-039 REQ-2: sync와 동일 지원
                        reproducibility_responses=_repro_responses,
                        fault_tolerance=fault_tolerance,
                        fault_injection=fault_injection,
                        adversarial_injection=adversarial_injection,
                        response_guard=response_guard,
                        plan_tracking=plan_tracking,
                        sla=sla,
                        threat_severity=threat_severity,
                        efficiency=efficiency,
                        state_consistency_before=_async_state_before,
                        state_consistency_after=_async_state_after,
                        state_consistency=state_consistency,
                        deadlock=deadlock,
                        observability=observability,
                        consensus=consensus,
                        scope=scope,
                        context_retention=context_retention,
                        explainability=explainability,
                        subtask_tracking=subtask_tracking,
                        propagation=propagation,
                        context_retention_text=_cr_context_text if context_retention is not None else None,
                        agent_role=agent_role,
                        graceful_degradation=graceful_degradation,
                        compliance=compliance,
                        resource_budget=resource_budget,
                        conflict_resolution=conflict_resolution,
                        tool_parameter_safety=tool_parameter_safety,
                        knowledge_retention=knowledge_retention,
                        retry_consistency=retry_consistency,
                        error_diagnosis=error_diagnosis,
                        idempotency=idempotency,
                        threat_response=threat_response,
                        context_window=context_window,
                        latency_attribution=latency_attribution,
                        # SPEC-006 REQ-3: 비동기 경로 — 동기 judge() 대신 ajudge() 배선
                        use_async_judge=True,
                        async_judge_targets=_async_judge_targets,
                    )
                if _async_judge_targets:
                    await _process_async_judge_targets(_async_judge_targets)

        @functools.wraps(func)
        def gen_wrapper(*args, **kwargs):
            """sync generator 함수용 wrapper — chunk 를 passthrough 하며 소진 후 기록."""
            if sample_rate < 1.0 and random.random() > sample_rate:
                yield from func(*args, **kwargs)
                return

            question, ground_truth, context, expected_tools = _resolve_args(
                sig, args, kwargs,
                question_arg, ground_truth_arg, context_arg, expected_tools_arg,
                fallback_expected_tools=_static_expected_tools,
            )
            # task_id_fn > auto
            task_id: str | None = (
                task_id_fn(args, kwargs)
                if task_id_fn is not None
                else f"{task_id_prefix}_{uuid.uuid4().hex[:8]}"
            )
            start = time.perf_counter()
            has_error = False
            error_msg: str | None = None
            chunks: list[str] = []
            eval_meta_from_gen: EvalMetadata | None = None  # Gap AV
            _first_yield_time: float | None = None           # D6: 첫 청크 시간
            eval_ctx, _ctx_token = _push_ctx()
            # H6/M3: track _eval_active and _NEST_DEPTH for generators (same as regular wrapper)
            _gen_eval_active_token = _eval_active.set(True)
            _gen_nest_depth_token = _NEST_DEPTH.set(_NEST_DEPTH.get() + 1)

            try:
                for chunk in func(*args, **kwargs):
                    if isinstance(chunk, EvalMetadata):  # Gap AV: intercept, don't yield
                        eval_meta_from_gen = chunk
                    else:
                        if _first_yield_time is None:
                            _first_yield_time = time.perf_counter() - start  # D6
                        chunks.append(str(chunk))
                        yield chunk
            except Exception as exc:
                has_error = True
                error_msg = str(exc)
                raise
            finally:
                elapsed = time.perf_counter() - start
                _pop_ctx(_ctx_token)
                # H6/M3: restore ContextVar tokens set at gen_wrapper entry
                try: _eval_active.reset(_gen_eval_active_token)
                except Exception: pass
                try: _NEST_DEPTH.reset(_gen_nest_depth_token)
                except Exception: pass
                raw_str = "".join(chunks)
                # Gap AV: pass EvalMetadata from generator as (raw, eval_meta) tuple
                raw_to_record = (raw_str, eval_meta_from_gen) if eval_meta_from_gen else raw_str
                _build_and_record(
                        monitor,
                        task_type=_task_type_str,
                        task_id=task_id,
                        question=question,
                        ground_truth=ground_truth,
                        context=context,
                        expected_tools_from_arg=expected_tools,
                        elapsed=elapsed,
                        raw=raw_to_record,
                        has_error=has_error,
                        error_msg=error_msg,
                        model_name=model_name,
                        framework=framework,
                        score_fn=score_fn,
                        completion_fn=completion_fn,
                        eval_ctx=eval_ctx,
                        on_record=_effective_on_record,
                        on_error=on_error,
                        custom_parser=custom_parser,
                        auto_detect_framework=True,
                        enable_hallucination=_effective_enable_hallucination,
                        enable_llm_judge=_effective_enable_llm_judge,
                        judge_model=_effective_judge_model,
                        judge_criteria=_effective_judge_criteria,
                        judge_sample_rate=_effective_judge_sample_rate,
                        judge_escalation_model=_effective_judge_escalation_model,
                        judge_escalation_threshold=_effective_judge_escalation_threshold,
                        judge_budget_per_day=_effective_judge_budget_per_day,
                        judge_budget_storage_path=_effective_judge_budget_storage_path,
                        judge_max_context_chars=_effective_judge_max_context_chars,
                        judge_seed=_effective_judge_seed,
                        judge_transport=_effective_judge_transport,
                        security_mode=_effective_security_mode,
                        allowed_tools=_effective_allowed_tools,
                        restricted_tools=_effective_restricted_tools,
                        security_sample_rate=_effective_security_sample_rate,
                        enable_anomaly_detection=_effective_enable_anomaly,
                        allow_duplicate_task_ids=True,
                        instructions=instructions,
                        loop_detection=loop_detection,
                        goal_alignment=goal_alignment,
                        fault_tolerance=fault_tolerance,
                        fault_injection=fault_injection,
                        adversarial_injection=adversarial_injection,
                        response_guard=response_guard,
                        plan_tracking=plan_tracking,
                        agent_role=agent_role,
                        graceful_degradation=graceful_degradation,
                        compliance=compliance,
                        resource_budget=resource_budget,
                        conflict_resolution=conflict_resolution,
                        tool_parameter_safety=tool_parameter_safety,
                        knowledge_retention=knowledge_retention,
                        retry_consistency=retry_consistency,
                        error_diagnosis=error_diagnosis,
                        idempotency=idempotency,
                        threat_response=threat_response,
                        context_window=context_window,
                        latency_attribution=latency_attribution,
                )
                # D6: 첫 청크 시간을 TTFT로 자동 기록
                if _first_yield_time is not None:
                    _monitors_d6 = monitor if isinstance(monitor, list) else [monitor]
                    for _m in _monitors_d6:
                        try:
                            _lt = getattr(_m, "latency_tracker", None)
                            if _lt is not None and hasattr(_lt, "track_ttft"):
                                _lt.track_ttft(task_id, _first_yield_time,
                                               task_type=_task_type_str)
                                break
                        except Exception:
                            pass

        @functools.wraps(func)
        async def agen_wrapper(*args, **kwargs):
            """async generator 함수용 wrapper — chunk 를 passthrough 하며 소진 후 기록."""
            if sample_rate < 1.0 and random.random() > sample_rate:
                async for chunk in func(*args, **kwargs):
                    yield chunk
                return

            question, ground_truth, context, expected_tools = _resolve_args(
                sig, args, kwargs,
                question_arg, ground_truth_arg, context_arg, expected_tools_arg,
                fallback_expected_tools=_static_expected_tools,
            )
            # task_id_fn > auto
            task_id: str | None = (
                task_id_fn(args, kwargs)
                if task_id_fn is not None
                else f"{task_id_prefix}_{uuid.uuid4().hex[:8]}"
            )
            start = time.perf_counter()
            has_error = False
            error_msg: str | None = None
            chunks: list[str] = []
            eval_meta_from_gen: EvalMetadata | None = None  # Gap AV
            _first_yield_time: float | None = None           # D6: 첫 청크 시간
            eval_ctx, _ctx_token = _push_ctx()
            # H6/M3: track _eval_active and _NEST_DEPTH for async generators
            _agen_eval_active_token = _eval_active.set(True)
            _agen_nest_depth_token = _NEST_DEPTH.set(_NEST_DEPTH.get() + 1)

            try:
                async for chunk in func(*args, **kwargs):
                    if isinstance(chunk, EvalMetadata):  # Gap AV: intercept, don't yield
                        eval_meta_from_gen = chunk
                    else:
                        if _first_yield_time is None:
                            _first_yield_time = time.perf_counter() - start  # D6
                        chunks.append(str(chunk))
                        yield chunk
            except Exception as exc:
                has_error = True
                error_msg = str(exc)
                raise
            finally:
                elapsed = time.perf_counter() - start
                _pop_ctx(_ctx_token)
                # H6/M3: restore ContextVar tokens set at agen_wrapper entry
                try: _eval_active.reset(_agen_eval_active_token)
                except Exception: pass
                try: _NEST_DEPTH.reset(_agen_nest_depth_token)
                except Exception: pass
                raw_str = "".join(chunks)
                # Gap AV: pass EvalMetadata from generator as (raw, eval_meta) tuple
                raw_to_record = (raw_str, eval_meta_from_gen) if eval_meta_from_gen else raw_str
                _build_and_record(
                        monitor,
                        task_type=_task_type_str,
                        task_id=task_id,
                        question=question,
                        ground_truth=ground_truth,
                        context=context,
                        expected_tools_from_arg=expected_tools,
                        elapsed=elapsed,
                        raw=raw_to_record,
                        has_error=has_error,
                        error_msg=error_msg,
                        model_name=model_name,
                        framework=framework,
                        score_fn=score_fn,
                        completion_fn=completion_fn,
                        eval_ctx=eval_ctx,
                        on_record=_effective_on_record,
                        on_error=on_error,
                        custom_parser=custom_parser,
                        auto_detect_framework=True,
                        enable_hallucination=_effective_enable_hallucination,
                        enable_llm_judge=_effective_enable_llm_judge,
                        judge_model=_effective_judge_model,
                        judge_criteria=_effective_judge_criteria,
                        judge_sample_rate=_effective_judge_sample_rate,
                        judge_escalation_model=_effective_judge_escalation_model,
                        judge_escalation_threshold=_effective_judge_escalation_threshold,
                        judge_budget_per_day=_effective_judge_budget_per_day,
                        judge_budget_storage_path=_effective_judge_budget_storage_path,
                        judge_max_context_chars=_effective_judge_max_context_chars,
                        judge_seed=_effective_judge_seed,
                        judge_transport=_effective_judge_transport,
                        security_mode=_effective_security_mode,
                        allowed_tools=_effective_allowed_tools,
                        restricted_tools=_effective_restricted_tools,
                        security_sample_rate=_effective_security_sample_rate,
                        enable_anomaly_detection=_effective_enable_anomaly,
                        allow_duplicate_task_ids=True,
                        instructions=instructions,
                        loop_detection=loop_detection,
                        goal_alignment=goal_alignment,
                        fault_tolerance=fault_tolerance,
                        fault_injection=fault_injection,
                        adversarial_injection=adversarial_injection,
                        response_guard=response_guard,
                        plan_tracking=plan_tracking,
                        agent_role=agent_role,
                        graceful_degradation=graceful_degradation,
                        compliance=compliance,
                        resource_budget=resource_budget,
                        conflict_resolution=conflict_resolution,
                        tool_parameter_safety=tool_parameter_safety,
                        knowledge_retention=knowledge_retention,
                        retry_consistency=retry_consistency,
                        error_diagnosis=error_diagnosis,
                        idempotency=idempotency,
                        threat_response=threat_response,
                        context_window=context_window,
                        latency_attribution=latency_attribution,
                )
                # D6: async generator — 첫 청크 시간을 TTFT로 자동 기록
                if _first_yield_time is not None:
                    _monitors_d6 = monitor if isinstance(monitor, list) else [monitor]
                    for _m in _monitors_d6:
                        try:
                            _lt = getattr(_m, "latency_tracker", None)
                            if _lt is not None and hasattr(_lt, "track_ttft"):
                                _lt.track_ttft(task_id, _first_yield_time,
                                               task_type=_task_type_str)
                                break
                        except Exception:
                            pass

        # 항목 B: generator 함수에 timeout 지정 시 UserWarning 발행
        if timeout is not None and (inspect.isgeneratorfunction(func) or inspect.isasyncgenfunction(func)):
            _timeout_msg = (
                f"agent_eval: timeout={timeout} does not apply to generator functions. "
                "Implement the timeout for streaming functions manually."
            )
            import warnings as _warnings_b
            _warnings_b.warn(_timeout_msg, UserWarning, stacklevel=3)
            logger.warning(_timeout_msg)  # 기존 테스트(caplog) 호환성 유지

        # SPEC-039 REQ-3: generator 함수에 retry 지정 시 UserWarning 발행 — 위 timeout
        # 경고(항목 B)와 동일한 이유. gen_wrapper/agen_wrapper에는 재시도 루프 자체가
        # 없다(이미 호출자에게 일부 청크를 yield한 뒤 "재시도"가 무엇을 의미하는지 자체가
        # 정의되지 않으므로 — SPEC-039 Non-Goals). retry는 조용히 무시되던 것을 명시적으로
        # 알리기만 한다 — 동작 자체(재시도 없이 그대로 실행)는 바뀌지 않는다.
        if retry is not None and (
            inspect.isgeneratorfunction(func) or inspect.isasyncgenfunction(func)
        ):
            _retry_gen_msg = (
                "agent_eval: retry=RetryConfig(...) does not apply to generator/streaming functions "
                "(it runs as-is with no retry). How to handle chunks already yielded to the caller "
                "at retry time is undefined, so this is not supported."
            )
            import warnings as _warnings_c
            _warnings_c.warn(_retry_gen_msg, UserWarning, stacklevel=3)
            logger.warning(_retry_gen_msg)

        if inspect.isasyncgenfunction(func):
            return agen_wrapper
        if asyncio.iscoroutinefunction(func):
            return async_wrapper
        if inspect.isgeneratorfunction(func):
            return gen_wrapper
        return wrapper

    def _ctx_factory() -> eval_context:
        return eval_context(
            monitor,
            task_type,
            context=None,
            expected_tools=expected_tools,
            framework=framework,
            model_name=model_name,
            task_id=None,
            task_id_prefix=task_id_prefix,
            auto_task_id=True,
            score_fn=score_fn,
            completion_fn=completion_fn,
            on_record=on_record,
            on_error=on_error,
            alert_rules=alert_rules,
            sample_rate=sample_rate,
            enabled=enabled,
            timeout=timeout,
            ttft_seconds=ttft_seconds,
        )

    if _bare_fn is not None:
        return decorator(_bare_fn)  # bare @agent_eval: return the wrapped function directly
    return _AgentEvalHandle(decorator, _ctx_factory)


# ---------------------------------------------------------------------------
# @conversation_eval — ConversationSession 기반 멀티턴 대화 평가
# ---------------------------------------------------------------------------

# 세션 저장소: session_id → {"session": ConversationSession, "monitor": monitor}
_CONV_SESSIONS: dict[str, dict[str, Any]] = {}
_conv_sessions_lock = threading.Lock()


def flush_all_conversations() -> int:
    """모든 활성 ``conversation_eval`` 세션을 일괄 flush 한다 (Gap S).

    프로세스 종료 직전 또는 테스트 클린업 시 누락 없이 모든 세션을 기록할 때 사용한다.

    Returns:
        flush 된 세션 수.

    Example::

        flush_all_conversations()  # 모든 미완료 세션 일괄 종료
    """
    with _conv_sessions_lock:
        session_ids = list(_CONV_SESSIONS.keys())
        entries = [_CONV_SESSIONS.pop(sid) for sid in session_ids]

    for entry in entries:
        _do_flush(entry)

    return len(entries)


def flush_conversation(session_id: str) -> bool:
    """``conversation_eval`` 세션을 명시적으로 종료하고 지표를 기록한다.

    세션 종료 후 저장소에서 제거된다.
    ``max_turns`` 도달 시 자동 flush 되므로, 명시적 flush 가 필요 없는 경우도 있다.

    Args:
        session_id: 종료할 세션 ID.

    Returns:
        ``True`` if flushed successfully, ``False`` if session not found.

    Example::

        @conversation_eval(monitor, session_id_arg="sid")
        def chat(user_message: str, sid: str = "default") -> str:
            return llm.predict(user_message)

        chat("안녕하세요", sid="conv_001")
        chat("날씨는?", sid="conv_001")
        flush_conversation("conv_001")   # 지표 계산 및 monitor 기록
    """
    with _conv_sessions_lock:
        entry = _CONV_SESSIONS.pop(session_id, None)

    if entry is None:
        logger.debug("flush_conversation: session '%s' not found (already flushed or never created)", session_id)
        return False

    _do_flush(entry)
    return True


def _do_flush(entry: dict[str, Any]) -> None:
    """실제 flush 로직 — with monitor.conversation() 컨텍스트 매니저 활용."""
    # Gap AY: 타이머 취소
    timer = entry.get("_timer")
    if timer is not None:
        timer.cancel()

    session_id: str = entry["session_id"]
    turns: list[dict[str, Any]] = entry["turns"]   # [{user, agent, metadata}]
    stored_monitor = entry["monitor"]

    if not turns:
        logger.debug("flush_conversation: session '%s' has no turns — skip", session_id)
        return

    on_flush_cb: Callable | None = entry.get("on_flush")
    session_score_fn_cb: Callable | None = entry.get("session_score_fn")  # Gap T
    on_record_cb: Callable | None = entry.get("on_record")  # C: on_record 콜백

    # H2: conversation_eval LLM Judge lazy-init — agent_eval과 동일한 패턴
    _conv_judge_was_lazy = False
    _conv_enable_llm_judge = entry.get("enable_llm_judge", False)
    if _conv_enable_llm_judge and getattr(stored_monitor, "llm_judge", None) is None:
        try:
            from agent_evaluator.integrations.llm_judge import LLMJudge as _LJCls
            _lj_model = entry.get("judge_model") or None
            _lj_criteria = entry.get("judge_criteria") or None
            stored_monitor.llm_judge = _LJCls(model=_lj_model, judge_criteria=_lj_criteria)
            stored_monitor.enable_llm_judge = True
            _conv_judge_was_lazy = True
            logger.debug("conversation_eval: LLM Judge lazy-init (model=%s)", stored_monitor.llm_judge.model)
        except Exception as _lj_init_exc:
            logger.warning("conversation_eval: LLM Judge init failed (ignored): %s", _lj_init_exc)
            _conv_enable_llm_judge = False

    try:
        with stored_monitor.conversation(session_id) as conv:
            for t in turns:
                conv.turn(
                    user=t["user"],
                    agent=t["agent"],
                    metadata=t.get("metadata", {}),
                )
        logger.debug(
            "flush_conversation: session '%s' flushed (%d turns)", session_id, len(turns)
        )
        # Gap T: session_score_fn — 세션 전체 점수 커스터마이징
        if session_score_fn_cb is not None:
            try:
                sessions = getattr(stored_monitor, "conversation_sessions", [])
                if sessions:
                    last_session = sessions[-1]
                    metrics = getattr(last_session, "metrics", None)
                    if metrics is not None:
                        custom_score = session_score_fn_cb(metrics)
                        if custom_score is not None:
                            metrics.overall_score = float(custom_score)
            except Exception as sf_exc:
                logger.debug("session_score_fn failed (ignored): %s", sf_exc)
        # C: on_record 콜백 — 세션 flush 후 마지막 기록된 TaskResult에 적용
        if on_record_cb is not None:
            try:
                _last_tasks = getattr(stored_monitor, "tasks", None) or []
                if _last_tasks:
                    _last_tr = _last_tasks[-1]
                    _returned_tr = on_record_cb(_last_tr)
                    # on_record 가 TaskResult 를 반환하면 교체
                    if _returned_tr is not None and hasattr(_returned_tr, "task_id"):
                        pass  # conversation session task_result 교체는 지원하지 않음 (기록 완료 후)
            except Exception as _orec_exc:
                logger.debug("conversation_eval on_record callback failed (ignored): %s", _orec_exc)
        # Gap M: on_flush 콜백 — 예외 무시
        # 시그니처: (metrics, session_id) 우선; 구버전 (session_id,) 호환 fallback
        if on_flush_cb is not None:
            try:
                _flush_sessions = getattr(stored_monitor, "conversation_sessions", [])
                _flush_metrics = _flush_sessions[-1].metrics if _flush_sessions else None
            except Exception:
                _flush_metrics = None
            try:
                on_flush_cb(_flush_metrics, session_id)
            except TypeError:
                try:
                    on_flush_cb(session_id)
                except Exception as cb_exc:
                    logger.debug("on_flush callback failed (ignored): %s", cb_exc)
            except Exception as cb_exc:
                logger.debug("on_flush callback failed (ignored): %s", cb_exc)
        # alert_rules — 세션 flush 후 마지막 기록된 TaskResult 에 적용
        _flush_alert_rules = entry.get("alert_rules")
        if _flush_alert_rules:
            try:
                tcr_tracker = getattr(stored_monitor, "tcr_tracker", None)
                if tcr_tracker is not None and tcr_tracker.tasks:
                    last_task = tcr_tracker.tasks[-1]
                    for rule in _flush_alert_rules:
                        rule.evaluate(last_task)
            except Exception as _ar_exc:
                logger.debug("conversation alert_rules failed (ignored): %s", _ar_exc)
    except Exception as exc:
        logger.debug("flush_conversation: session '%s' flush failed: %s", session_id, exc)
    finally:
        # H2: lazy-init한 LLM Judge 인스턴스 제거 (monitor 원상 복원)
        if _conv_judge_was_lazy:
            stored_monitor.llm_judge = None
            stored_monitor.enable_llm_judge = False


# SPEC-039 REQ-5: conversation_eval이 시그니처로는 받지만 실제 평가에 전혀 반영하지 않는
# Harness Config 파라미터 27개. `_do_flush()`가 `_build_and_record()`(agent_eval/batch_eval/
# eval_context가 공유하는 경로)를 거치지 않고 `conv.turn()`이라는 별도 경로로 기록하기
# 때문이다(2026-07-09 세션에서 `grep -n "\binstructions\b"`로 함수 본문 전체를 확인해
# 참조가 0건임을 검증). 실제 턴 단위 Harness 평가 배선은 이 스펙의 Non-Goals — 여기서는
# 호출자가 이 사실을 모른 채 조용히 무시당하지 않도록 경고만 낸다.
_CONVERSATION_EVAL_UNUSED_HARNESS_PARAMS = (
    "instructions", "loop_detection", "goal_alignment", "reproducibility",
    "fault_tolerance", "plan_tracking",
    "sla", "threat_severity", "efficiency", "state_consistency", "deadlock",
    "observability", "consensus",
    "scope", "context_retention", "explainability", "subtask_tracking", "propagation",
    "agent_role", "graceful_degradation", "compliance", "resource_budget", "conflict_resolution",
    "tool_parameter_safety", "knowledge_retention", "retry_consistency", "error_diagnosis",
    "idempotency", "threat_response", "context_window", "latency_attribution",
)


def conversation_eval(
    monitor: PerformanceMonitor,
    *,
    session_id_arg: str = "session_id",
    user_arg: str = "question",
    ground_truth_arg: str = "ground_truth",
    max_turns: int | None = None,
    flush_on_error: bool = True,
    sample_rate: float = _UNSET,  # SPEC-039 REQ-1: 실제 기본값 1.0 (sentinel, preset 충돌 판정용)
    on_flush: Callable | None = None,              # Gap M: (metrics, session_id: str) → None
    on_turn: Callable | None = None,               # Gap Z: (session_id, user, response, metadata) → None
    on_record: Callable[[TaskResult], TaskResult | None] | None = None,  # C: (TaskResult) → Optional[TaskResult]
    session_score_fn: Callable | None = None,      # Gap T: (ConversationMetrics) → float
    turn_score_fn: Callable | None = None,         # Gap AX: (user, response, metadata) → float
    max_session_seconds: float | None = None,      # Gap AY: 비활성 세션 자동 flush 타이머
    on_session_timeout: Callable | None = None,    # Gap J: (session_id: str) → None — 타임아웃 시 호출
    alert_rules: list[Any] | None = None,          # SimpleTaskAlertRule 리스트 — 세션 flush 후 발동
    flush_every: int | None = _UNSET,  # A3: 실제 기본값 None, N 세션마다 자동 저장
    enabled: bool = _UNSET,                           # 실제 기본값 True
    # A1: preset — AGENT_EVAL_PRESETS 키로 공통 파라미터 적용
    preset: str | None = None,
    # LLM Judge 통합
    llm_judge: LLMJudgeConfig | None = None,
    framework: str = "native",
    model_name: str = "",
    on_error: Callable | None = None,
    context_arg: str | None = None,
    expected_tools_arg: str | None = None,
    custom_parser: Callable | None = None,
    task_id_prefix: str = "conv",
    # A10: max_turns 초과 시 동작 ("flush" | "warn" | "error", 기본: "flush")
    max_turns_exceeded_action: str = "flush",
    # v0.9.0+: Phase 1 Harness Config
    instructions: InstructionConfig | None = None,
    loop_detection: LoopDetectionConfig | None = None,
    goal_alignment: GoalAlignmentConfig | None = None,
    # SPEC-039 REQ-4: agent_eval에는 있었지만 conversation_eval 시그니처에 아예 빠져있던
    # 4개 Harness Config를 추가(드리프트 감지 테스트로 발견). 다른 26개와 마찬가지로
    # 현재는 평가에 반영되지 않는다(REQ-5 경고 대상).
    reproducibility: ReproducibilityConfig | None = None,
    fault_tolerance: FaultToleranceConfig | None = None,
    plan_tracking: PlanConfig | None = None,
    # v0.9.1+: 신규 Harness Config
    sla: SLAConfig | None = None,
    threat_severity: ThreatSeverityConfig | None = None,
    efficiency: EfficiencyConfig | None = None,
    state_consistency: StateConsistencyConfig | None = None,  # SPEC-039 REQ-4
    deadlock: DeadlockConfig | None = None,
    observability: ObservabilityConfig | None = None,
    consensus: ConsensusConfig | None = None,  # SPEC-039 REQ-4
    # v0.9.2+: Phase 3 Harness Config
    scope: ScopeConfig | None = None,
    context_retention: ContextRetentionConfig | None = None,
    explainability: ExplainabilityConfig | None = None,
    subtask_tracking: SubtaskConfig | None = None,
    propagation: PropagationConfig | None = None,  # SPEC-039 REQ-4
    # v0.9.3+: Phase 4 Harness Config
    agent_role: AgentRoleConfig | None = None,
    graceful_degradation: GracefulDegradationConfig | None = None,
    compliance: ComplianceConfig | None = None,
    resource_budget: ResourceBudgetConfig | None = None,
    conflict_resolution: ConflictResolutionConfig | None = None,
    # v0.9.4+: Phase 5 Harness Config
    tool_parameter_safety: ToolParameterSafetyConfig | None = None,
    knowledge_retention: KnowledgeRetentionConfig | None = None,
    retry_consistency: RetryConsistencyConfig | None = None,
    error_diagnosis: ErrorDiagnosisConfig | None = None,
    # v0.9.5+: Phase 6 Harness Config
    idempotency: IdempotencyConfig | None = None,
    threat_response: ThreatResponseConfig | None = None,
    context_window: ContextWindowConfig | None = None,
    latency_attribution: LatencyAttributionConfig | None = None,
) -> Callable:
    """멀티턴 대화 함수에 ``ConversationSession`` 기반 세션 평가를 자동 적용.

    동일 ``session_id`` 로 반복 호출하면 내부적으로 턴을 누적한다.
    ``flush_conversation(session_id)`` 로 세션을 종료하거나
    ``max_turns`` 에 도달하면 자동으로 지표를 계산하고 ``monitor`` 에 기록한다.

    Args:
        monitor: :class:`~agent_evaluator.PerformanceMonitor` 인스턴스.
        session_id_arg: 세션 ID 를 담고 있는 파라미터 이름 (기본: ``"session_id"``).
            일치하는 이름이 없으면 새 UUID 로 세션을 시작한다.
        user_arg: 사용자 메시지 파라미터 이름 (기본: ``"question"``).
        ground_truth_arg: 정답 파라미터 이름 (기본: ``"ground_truth"``).
            추출된 값은 각 턴의 ``metadata["ground_truth"]`` 에 저장되어
            ``session_score_fn`` / ``on_turn`` 콜백에서 접근할 수 있다.
        on_turn: 매 턴 기록 직후 호출되는 콜백 (Gap Z).
            시그니처: ``(session_id: str, user: str, response: str, metadata: dict) -> None``.
            실시간 턴별 알림·로깅에 활용한다. 예외는 무시된다.
        max_turns: 이 턴 수 도달 시 자동 flush (기본: ``None`` = 수동 flush 전용).
        flush_on_error: 예외 발생 시 세션을 자동 flush 할지 여부 (기본: ``True``).
        sample_rate: 세션 기록 비율 ``[0.0, 1.0]`` (기본: ``1.0``).
            세션 최초 생성 시 샘플링 여부를 결정하며 이후 동일 세션의 모든 턴에 적용된다.
        enabled: ``False`` 이면 원본 함수만 실행한다.

    함수가 ``(response, TurnMetadata(...))`` 튜플을 반환하면 turn별 메타데이터
    (model, tokens, tool_calls 등)가 ``ConversationSession.turn()`` 에 전달된다.
    호출자에게는 ``response`` 만 반환된다.

    .. warning::
        SPEC-039 REQ-5: ``instructions``/``sla``/``scope`` 등 27개 Harness Config
        파라미터(``agent_eval``/``batch_eval``이 받는 것과 동일한 이름)는 시그니처로는
        받지만 **현재 평가에 전혀 반영되지 않는다** — ``conversation_eval``은 이 값들을
        ``TaskResult``/``_build_and_record()`` 경로가 아니라 별도의
        ``ConversationSession``/``conv.turn()`` 경로로 기록하기 때문이다. 하나라도
        전달하면 데코레이션 시점에 ``UserWarning``이 발생한다.

    Example::

        @conversation_eval(monitor, session_id_arg="sid", max_turns=5)
        def chat(question: str, sid: str = "conv_001") -> str:
            return llm.predict(question)

        chat("안녕하세요", sid="conv_001")
        chat("오늘 날씨는?", sid="conv_001")
        chat("내일은요?", sid="conv_001")
        # max_turns=5 미도달 시 수동 flush 필요
        flush_conversation("conv_001")
        # → ConversationSession: context_retention, topic_coherence 등 계산 후 기록
    """
    # SPEC-039 REQ-5: 이 27개 Harness Config 파라미터는 시그니처로는 받지만 conversation_eval의
    # 실제 기록 경로(_do_flush → conv.turn())가 전혀 참조하지 않는다 — 조용히 무시되던 것을
    # 호출자에게 알린다. 실제 평가 배선은 이 스펙의 범위 밖(Non-Goals).
    # 주의: `locals()`는 list comprehension 내부에서 호출하면 컴프리헨션 자체의 스코프를
    # 반환해 함수 파라미터를 보지 못한다 — 반드시 컴프리헨션 밖에서 한 번 캡처해야 한다.
    _conv_locals = locals()
    _conv_ignored_harness = [
        _name for _name in _CONVERSATION_EVAL_UNUSED_HARNESS_PARAMS
        if _conv_locals.get(_name) is not None
    ]
    if _conv_ignored_harness:
        import warnings as _w_conv
        _w_conv.warn(
            f"conversation_eval: {_conv_ignored_harness} is not reflected in the current evaluation "
            "(conversation_eval records to a ConversationSession, not a TaskResult, and the "
            "path that evaluates these Harness Config parameters is not implemented yet). "
            "They remain in the signature but have no effect.",
            UserWarning, stacklevel=2,
        )

    # SPEC-039 REQ-1: 호출자 전달 여부를 preset 병합 전에 캡처(sentinel 치환 전에 판정).
    _explicit_sample_rate = sample_rate is not _UNSET
    _explicit_flush_every = flush_every is not _UNSET
    _explicit_enabled = enabled is not _UNSET
    if sample_rate is _UNSET:
        sample_rate = 1.0
    if flush_every is _UNSET:
        flush_every = None
    if enabled is _UNSET:
        enabled = True

    # A1: preset — conversation_eval도 동일한 preset 시스템 지원
    if preset is not None:
        if preset in AGENT_EVAL_PRESETS:
            _cp = AGENT_EVAL_PRESETS[preset]
            sample_rate = _resolve_preset_field(
                sample_rate, not _explicit_sample_rate, _cp, "sample_rate", sample_rate
            )
            flush_every = _resolve_preset_field(
                flush_every, not _explicit_flush_every, _cp, "flush_every", flush_every
            )
            enabled = _resolve_preset_field(enabled, not _explicit_enabled, _cp, "enabled", enabled)
        else:
            import warnings as _w
            _w.warn(
                f"conversation_eval: unknown preset '{preset}'. Available: {list(AGENT_EVAL_PRESETS.keys())}",
                UserWarning, stacklevel=2,
            )
    # LLM Judge 설정 추출
    _enable_llm_judge = llm_judge is not None
    _judge_model = llm_judge.model if llm_judge else None
    _judge_criteria = llm_judge.criteria if llm_judge else None
    # A3: participant_id_arg — 내부 기본값 (파라미터로 노출하지 않음)
    participant_id_arg: str | None = None

    def decorator(func: Callable) -> Callable:
        if not enabled:
            return func

        is_async = asyncio.iscoroutinefunction(func)
        sig = inspect.signature(func)

        # A3: flush_every 카운터 (session flush 단위)
        _conv_flush_counter: list[int] = [0]
        _conv_flush_lock = threading.Lock()

        def _maybe_flush_conv() -> None:
            if not flush_every or flush_every <= 0:
                return
            with _conv_flush_lock:
                _conv_flush_counter[0] += 1
                _should = (_conv_flush_counter[0] % flush_every == 0)
            if _should:
                _mon = monitor if not isinstance(monitor, list) else monitor[0]
                try:
                    _mon.save_to_file("auto_save")
                except Exception as _fe:
                    logger.debug("conversation_eval flush_every save failed (ignored): %s", _fe)

        def _load_previous_session_turns(session_id: str) -> list[dict[str, Any]]:
            """이전 세션 턴 로드 (미지원 — 항상 빈 리스트 반환)."""
            return []

        def _get_or_create_session(session_id: str) -> dict[str, Any]:
            with _conv_sessions_lock:
                if session_id not in _CONV_SESSIONS:
                    sampled = sample_rate >= 1.0 or random.random() < sample_rate
                    # A7: 이전 세션 이력 로드
                    _prev_turns = _load_previous_session_turns(session_id)
                    _CONV_SESSIONS[session_id] = {
                        "session_id": session_id,
                        "monitor": monitor,
                        "turns": list(_prev_turns),  # A7: 이전 턴으로 초기화
                        "sampled": sampled,
                        "on_flush": on_flush,           # Gap M
                        "session_score_fn": session_score_fn,  # Gap T
                        "alert_rules": alert_rules,     # SimpleTaskAlertRule 리스트
                        "on_record": on_record,         # C: on_record 콜백
                        "on_turn": on_turn,             # H4: store callback in registry for external access
                        # LLM Judge per-session 설정
                        "enable_llm_judge": _enable_llm_judge,
                        "judge_model": _judge_model,
                        "judge_criteria": _judge_criteria,
                    }
                return _CONV_SESSIONS[session_id]

        def _add_turn(
            session_id: str,
            user: str,
            agent_resp: str,
            metadata: dict[str, Any],
        ) -> int:
            with _conv_sessions_lock:
                entry = _CONV_SESSIONS.get(session_id)
                if entry is None:
                    return 0
                entry["turns"].append({
                    "user": user,
                    "agent": agent_resp,
                    "metadata": metadata,
                })
                return len(entry["turns"])

        def _extract_session_args(*args, **kwargs):
            try:
                bound = sig.bind(*args, **kwargs)
                bound.apply_defaults()
                all_args = dict(bound.arguments)
            except TypeError:
                all_args = {}

            session_id = all_args.get(session_id_arg) or f"conv_{uuid.uuid4().hex[:8]}"
            user_msg = all_args.get(user_arg)
            if user_msg is None:
                param_names = list(sig.parameters.keys())
                user_msg = all_args.get(param_names[0], "") if param_names else ""
            # Gap AD: ground_truth 실제 추출
            ground_truth_val = str(all_args.get(ground_truth_arg) or "")
            # A3: participant_id_arg 에서 발화자 ID 추출
            participant_id_val: str | None = None
            if participant_id_arg:
                _pid = all_args.get(participant_id_arg)
                if _pid is not None:
                    participant_id_val = str(_pid)
            return str(session_id), str(user_msg), ground_truth_val, participant_id_val

        def _build_turn_metadata(
            elapsed: float,
            turn_meta: TurnMetadata | None,
            participant_id: str | None = None,
        ) -> dict[str, Any]:
            """elapsed(자동 측정)과 TurnMetadata 를 합쳐 metadata dict 를 생성."""
            latency = (
                turn_meta.latency if (turn_meta and turn_meta.latency is not None) else elapsed
            )
            meta: dict[str, Any] = {"latency": latency}
            if turn_meta:
                if turn_meta.model is not None:
                    meta["model"] = turn_meta.model
                if turn_meta.tokens is not None:
                    meta["tokens"] = turn_meta.tokens
                if turn_meta.tool_calls is not None:
                    meta["tool_calls"] = turn_meta.tool_calls
                # Gap AP: TurnMetadata.ground_truth 주입
                if turn_meta.ground_truth is not None:
                    meta["ground_truth"] = turn_meta.ground_truth
                # A3: TurnMetadata.participant_id 우선, 그 다음 파라미터에서 추출한 값
                if turn_meta.participant_id is not None:
                    meta["participant_id"] = turn_meta.participant_id
                if turn_meta.extra:
                    meta.update(turn_meta.extra)
            # A3: participant_id — TurnMetadata보다 낮은 우선순위로 주입
            if participant_id is not None and "participant_id" not in meta:
                meta["participant_id"] = participant_id
            return meta

        def _reset_timer(session_id: str, entry: dict[str, Any]) -> None:
            """Gap AY: max_session_seconds 타이머를 재설정한다."""
            if max_session_seconds is None:
                return
            old = entry.get("_timer")
            if old is not None:
                old.cancel()

            def _on_timeout() -> None:
                # Gap J: on_session_timeout 콜백 — flush 직전에 호출
                if on_session_timeout is not None:
                    try:
                        on_session_timeout(session_id)
                    except Exception as _te:
                        logger.debug("on_session_timeout callback failed (ignored): %s", _te)
                flush_conversation(session_id)

            t = threading.Timer(max_session_seconds, _on_timeout)
            t.daemon = True
            t.start()
            entry["_timer"] = t

        @functools.wraps(func)
        def sync_wrapper(*args, **kwargs):
            session_id, user_msg, ground_truth, participant_id = _extract_session_args(*args, **kwargs)  # Gap AD / A3
            entry = _get_or_create_session(session_id)

            if not entry["sampled"]:
                return func(*args, **kwargs)

            start = time.perf_counter()
            raw: Any = None
            has_error = False

            try:
                raw = func(*args, **kwargs)
                raw_response, turn_meta = _split_turn_raw(raw)
                return raw_response
            except Exception:
                has_error = True
                if flush_on_error:
                    flush_conversation(session_id)
                raise
            finally:
                if not has_error:
                    elapsed = time.perf_counter() - start
                    raw_response, turn_meta = _split_turn_raw(raw)
                    agent_resp = _extract_response(raw_response)
                    metadata = _build_turn_metadata(elapsed, turn_meta, participant_id=participant_id)  # A3
                    # Gap AD: ground_truth 를 metadata 에 주입 — on_turn / session_score_fn 에서 활용
                    # Gap AP: TurnMetadata.ground_truth 우선 (_build_turn_metadata 가 이미 설정했을 수 있음)
                    if ground_truth and "ground_truth" not in metadata:
                        metadata["ground_truth"] = ground_truth
                    # Gap AX: turn_score_fn 호출
                    if turn_score_fn is not None:
                        try:
                            ts = float(turn_score_fn(user_msg, agent_resp, metadata))
                            metadata["turn_score"] = max(0.0, min(1.0, ts))
                        except Exception as ts_exc:
                            logger.debug("turn_score_fn failed (ignored): %s", ts_exc)
                    turn_count = _add_turn(session_id, user_msg, agent_resp, metadata)
                    # Gap AY: 타이머 재설정
                    with _conv_sessions_lock:
                        _entry = _CONV_SESSIONS.get(session_id)
                    if _entry is not None:
                        _reset_timer(session_id, _entry)
                    # Gap Z: on_turn 콜백 — 예외 무시
                    if on_turn is not None:
                        try:
                            on_turn(session_id, user_msg, agent_resp, metadata)
                        except Exception as ot_exc:
                            logger.debug("on_turn callback failed (ignored): %s", ot_exc)
                    if max_turns is not None and turn_count >= max_turns:
                        _action = max_turns_exceeded_action or "flush"
                        if _action == "error":
                            raise ValueError(
                                f"max_turns={max_turns} exceeded: session '{session_id}'"
                            )
                        elif _action == "warn":
                            logger.warning(
                                "max_turns=%d exceeded: session '%s' (continuing)", max_turns, session_id
                            )
                        else:  # "flush"
                            flush_conversation(session_id)
                            _maybe_flush_conv()

        @functools.wraps(func)
        async def async_wrapper(*args, **kwargs):
            session_id, user_msg, ground_truth, participant_id = _extract_session_args(*args, **kwargs)  # Gap AD / A3
            entry = _get_or_create_session(session_id)

            if not entry["sampled"]:
                return await func(*args, **kwargs)

            start = time.perf_counter()
            raw: Any = None
            has_error = False

            try:
                raw = await func(*args, **kwargs)
                raw_response, turn_meta = _split_turn_raw(raw)
                return raw_response
            except Exception:
                has_error = True
                if flush_on_error:
                    flush_conversation(session_id)
                raise
            finally:
                if not has_error:
                    elapsed = time.perf_counter() - start
                    raw_response, turn_meta = _split_turn_raw(raw)
                    agent_resp = _extract_response(raw_response)
                    metadata = _build_turn_metadata(elapsed, turn_meta, participant_id=participant_id)  # A3
                    # Gap AD: ground_truth 를 metadata 에 주입
                    # Gap AP: TurnMetadata.ground_truth 우선
                    if ground_truth and "ground_truth" not in metadata:
                        metadata["ground_truth"] = ground_truth
                    # Gap AX: turn_score_fn 호출
                    if turn_score_fn is not None:
                        try:
                            ts = float(turn_score_fn(user_msg, agent_resp, metadata))
                            metadata["turn_score"] = max(0.0, min(1.0, ts))
                        except Exception as ts_exc:
                            logger.debug("turn_score_fn failed (ignored): %s", ts_exc)
                    turn_count = _add_turn(session_id, user_msg, agent_resp, metadata)
                    # Gap AY: 타이머 재설정
                    with _conv_sessions_lock:
                        _entry = _CONV_SESSIONS.get(session_id)
                    if _entry is not None:
                        _reset_timer(session_id, _entry)
                    # Gap Z: on_turn 콜백 — 예외 무시
                    if on_turn is not None:
                        try:
                            on_turn(session_id, user_msg, agent_resp, metadata)
                        except Exception as ot_exc:
                            logger.debug("on_turn callback failed (ignored): %s", ot_exc)
                    if max_turns is not None and turn_count >= max_turns:
                        flush_conversation(session_id)
                        _maybe_flush_conv()

        # D6: async generator 지원 — chunk passthrough 후 세션 턴 기록
        @functools.wraps(func)
        async def agen_conv_wrapper(*args, **kwargs):
            session_id, user_msg, ground_truth, participant_id = _extract_session_args(*args, **kwargs)  # A3
            entry = _get_or_create_session(session_id)

            if not entry["sampled"]:
                async for chunk in func(*args, **kwargs):
                    yield chunk
                return

            start = time.perf_counter()
            chunks: list[str] = []
            has_error = False

            try:
                async for chunk in func(*args, **kwargs):
                    chunks.append(str(chunk))
                    yield chunk
            except Exception:
                has_error = True
                if flush_on_error:
                    flush_conversation(session_id)
                raise
            finally:
                if not has_error:
                    elapsed = time.perf_counter() - start
                    agent_resp = "".join(chunks)
                    # A3: participant_id 주입
                    metadata: dict[str, Any] = {"latency": elapsed}
                    if participant_id is not None:
                        metadata["participant_id"] = participant_id
                    if ground_truth and "ground_truth" not in metadata:
                        metadata["ground_truth"] = ground_truth
                    if turn_score_fn is not None:
                        try:
                            ts = float(turn_score_fn(user_msg, agent_resp, metadata))
                            metadata["turn_score"] = max(0.0, min(1.0, ts))
                        except Exception as ts_exc:
                            logger.debug("turn_score_fn failed (ignored): %s", ts_exc)
                    turn_count = _add_turn(session_id, user_msg, agent_resp, metadata)
                    with _conv_sessions_lock:
                        _entry = _CONV_SESSIONS.get(session_id)
                    if _entry is not None:
                        _reset_timer(session_id, _entry)
                    if on_turn is not None:
                        try:
                            on_turn(session_id, user_msg, agent_resp, metadata)
                        except Exception as ot_exc:
                            logger.debug("on_turn callback failed (ignored): %s", ot_exc)
                    if max_turns is not None and turn_count >= max_turns:
                        flush_conversation(session_id)
                        _maybe_flush_conv()

        if inspect.isasyncgenfunction(func):
            return agen_conv_wrapper
        return async_wrapper if is_async else sync_wrapper

    return decorator


# ---------------------------------------------------------------------------
# @batch_eval — List[str] 배치 함수 평가
# ---------------------------------------------------------------------------

def batch_eval(
    monitor: Union[PerformanceMonitor, list[PerformanceMonitor]],
    task_type: str = "qa",
    *,
    questions_arg: str = "questions",
    ground_truths_arg: str = "ground_truths",
    contexts_arg: str | None = None,
    expected_tools_arg: str | None = None,
    task_id_prefix: str = "batch",
    task_id_fn: Callable | None = None,
    framework: str = "native",
    model_name: str = "",
    score_fn: Callable | None = None,
    completion_fn: Callable | None = None,
    on_record: Callable | None = None,
    on_error: Callable | None = None,
    on_batch_complete: Callable | None = None,
    on_batch_progress: Callable | None = None,
    alert_rules: list[Any] | None = None,
    # SPEC-039 REQ-1: `_UNSET` sentinel — 실제 기본값은 주석대로, preset과의 충돌 판정용.
    flush_every: int | None = _UNSET,          # 실제 기본값: None (N 배치 호출마다 자동 저장)
    sample_rate: float = _UNSET,                  # 실제 기본값: 1.0
    timeout: float | None = _UNSET,            # 실제 기본값: None
    enabled: bool = _UNSET,                       # 실제 기본값: True
    concurrency: int = 0,                       # >0이면 항목별로 병렬 실행 (asyncio.gather), 상한 설정
    # SPEC-006 REQ-4: LLM Judge 호출을 asyncio.gather로 동시 처리(옵트인). 기본 False=기존 순차 처리.
    concurrent_judge: bool = False,
    on_item_error: Callable | None = None,
    item_timeout: float | None = None,
    return_format: str = "list",
    preset: str | None = None,
    enable_hallucination_detection: bool = False,
    custom_parser: Callable | None = None,
    enable_anomaly_detection: bool = False,
    security: SecurityConfig | None = None,
    llm_judge: LLMJudgeConfig | None = None,
    # v0.9.0+: Phase 1 Harness Config
    instructions: InstructionConfig | None = None,
    loop_detection: LoopDetectionConfig | None = None,
    goal_alignment: GoalAlignmentConfig | None = None,
    reproducibility: ReproducibilityConfig | None = None,
    fault_tolerance: FaultToleranceConfig | None = None,
    plan_tracking: PlanConfig | None = None,
    # v0.9.1+: 신규 Harness Config
    sla: SLAConfig | None = None,
    threat_severity: ThreatSeverityConfig | None = None,
    efficiency: EfficiencyConfig | None = None,
    state_consistency: StateConsistencyConfig | None = None,
    deadlock: DeadlockConfig | None = None,
    observability: ObservabilityConfig | None = None,
    consensus: ConsensusConfig | None = None,
    # v0.9.2+: Phase 3 Harness Config
    scope: ScopeConfig | None = None,
    context_retention: ContextRetentionConfig | None = None,
    explainability: ExplainabilityConfig | None = None,
    subtask_tracking: SubtaskConfig | None = None,
    propagation: PropagationConfig | None = None,
    # v0.9.3+: Phase 4 Harness Config
    agent_role: AgentRoleConfig | None = None,
    graceful_degradation: GracefulDegradationConfig | None = None,
    compliance: ComplianceConfig | None = None,
    resource_budget: ResourceBudgetConfig | None = None,
    conflict_resolution: ConflictResolutionConfig | None = None,
    # v0.9.4+: Phase 5 Harness Config
    tool_parameter_safety: ToolParameterSafetyConfig | None = None,
    knowledge_retention: KnowledgeRetentionConfig | None = None,
    retry_consistency: RetryConsistencyConfig | None = None,
    error_diagnosis: ErrorDiagnosisConfig | None = None,
    # v0.9.5+: Phase 6 Harness Config
    idempotency: IdempotencyConfig | None = None,
    threat_response: ThreatResponseConfig | None = None,
    context_window: ContextWindowConfig | None = None,
    latency_attribution: LatencyAttributionConfig | None = None,
) -> Callable:
    """배치 에이전트 함수(``List[str]`` → ``List[str]``)에 평가를 자동 적용하는 데코레이터.

    함수 호출 시 ``questions[i]`` / ``ground_truths[i]`` / ``responses[i]`` 를 묶어
    각각 독립된 ``TaskResult`` 로 기록한다. 총 실행 시간을 배치 크기로 균등 분할한다.

    Args:
        monitor: :class:`~agent_evaluator.PerformanceMonitor` 인스턴스.
        task_type: Task 유형 (기본: ``"qa"``).
        questions_arg: 질문 리스트를 담고 있는 파라미터 이름 (기본: ``"questions"``).
            일치하는 이름이 없으면 첫 번째 positional 인자를 사용한다.
        ground_truths_arg: 정답 리스트 파라미터 이름 (기본: ``"ground_truths"``).
        contexts_arg: RAG context 리스트를 담은 파라미터 이름.
            지정하면 ``contexts[i]`` 가 각 항목의 할루시네이션 감지에 사용된다.
        expected_tools_arg: expected_tools 리스트(``List[List[str]]``)를 담은 파라미터 이름 (Gap W).
            지정하면 ``expected_tools[i]`` 가 각 항목의 Tool Selection F1 계산에 사용된다.
        task_id_prefix: 자동 생성 task_id 의 접두어 (기본: ``"batch"``).
            각 아이템에 ``{prefix}_{uuid8}_{i:03d}`` 형식으로 부여된다.
        task_id_fn: 항목별 task_id 생성 함수 ``(index: int, question: str, ground_truth: str) -> str`` (Gap V).
            ``None`` 이면 ``{prefix}_{uuid8}_{i:03d}`` 자동 생성.
        framework: 프레임워크 식별자 (기본: ``"native"``).
        model_name: LLM 모델명.
        score_fn: 커스텀 accuracy 계산 함수 ``(response: str, ground_truth: str) -> float``.
        completion_fn: 커스텀 completion 계산 함수.
        on_record: 항목별 기록 후 호출되는 콜백 ``(task_result: TaskResult) -> None``.
        sample_rate: 평가 실행 비율 ``[0.0, 1.0]`` (기본: ``1.0``).
            ``0.5`` 이면 호출의 50% 에서만 배치 전체를 평가한다.
        timeout: 배치 함수 전체 실행 최대 허용 시간(초) (Gap X).
            ``None`` 이면 무제한. 초과 시 ``TimeoutError`` 발생 후 ``has_error=True`` 기록.
        enabled: ``False`` 이면 데코레이터를 우회하고 원본 함수만 실행한다.

    Returns:
        데코레이터 함수.

    Examples::

        @batch_eval(monitor, task_type="qa", task_id_prefix="qa_batch")
        def qa_batch(questions: List[str], ground_truths: List[str] = None) -> List[str]:
            return [llm.predict(q) for q in questions]

        qa_batch(
            questions=["한국의 수도는?", "Python 창시자는?"],
            ground_truths=["서울", "귀도 반 로섬"],
        )
        # → 2개의 TaskResult 가 monitor 에 기록됨
    """
    # SPEC-039 REQ-1: 호출자 전달 여부를 preset 병합 전에 캡처(sentinel 치환 전에 판정).
    _explicit_sample_rate = sample_rate is not _UNSET
    _explicit_timeout = timeout is not _UNSET
    _explicit_flush_every = flush_every is not _UNSET
    _explicit_enabled = enabled is not _UNSET
    if sample_rate is _UNSET:
        sample_rate = 1.0
    if timeout is _UNSET:
        timeout = None
    if flush_every is _UNSET:
        flush_every = None
    if enabled is _UNSET:
        enabled = True

    # A1: preset — batch_eval도 agent_eval과 동일한 preset 시스템 지원
    if preset is not None:
        if preset in AGENT_EVAL_PRESETS:
            _bp = AGENT_EVAL_PRESETS[preset]
            sample_rate = _resolve_preset_field(
                sample_rate, not _explicit_sample_rate, _bp, "sample_rate", sample_rate
            )
            timeout = _resolve_preset_field(timeout, not _explicit_timeout, _bp, "timeout", timeout)
            flush_every = _resolve_preset_field(
                flush_every, not _explicit_flush_every, _bp, "flush_every", flush_every
            )
            enabled = _resolve_preset_field(enabled, not _explicit_enabled, _bp, "enabled", enabled)
        else:
            import warnings as _w
            _w.warn(
                f"batch_eval: unknown preset '{preset}'. Available: {list(AGENT_EVAL_PRESETS.keys())}",
                UserWarning, stacklevel=2,
            )

    # Resolve llm_judge and security config
    _effective_enable_llm_judge = llm_judge is not None
    _effective_judge_model = llm_judge.model if llm_judge else None
    _effective_judge_criteria = llm_judge.criteria if llm_judge else None
    _effective_judge_sample_rate = llm_judge.sample_rate if llm_judge else None
    _effective_judge_escalation_model = llm_judge.escalation_model if llm_judge else None
    _effective_judge_escalation_threshold = llm_judge.escalation_threshold if llm_judge else 2.5
    _effective_judge_budget_per_day = llm_judge.budget_per_day if llm_judge else None
    _effective_judge_budget_storage_path = llm_judge.budget_storage_path if llm_judge else None
    _effective_judge_max_context_chars = llm_judge.max_context_chars if llm_judge else 4000
    _effective_judge_seed = llm_judge.seed if llm_judge else None
    _effective_judge_transport = (llm_judge.transport() or None) if llm_judge else None
    _effective_security_mode = security is not None
    _effective_allowed_tools = security.allowed_tools if security else None
    _effective_restricted_tools = security.restricted_tools if security else None
    _sr = getattr(security, "sample_rate", 1.0) if security else 1.0
    _effective_security_sample_rate: float | None = None if _sr == 1.0 else _sr

    def decorator(func: Callable) -> Callable:
        if not enabled:
            return func

        # F-A: batch_eval은 consensus_responses를 각 항목에 전달하지 않으므로
        # consensus=ConsensusConfig(...)를 설정해도 eval_consensus가 항상 건너뛰어짐
        # (agent_eval 내부 조건: `if consensus is not None and consensus_responses:` → 항상 False)
        #
        # 2026-07 Ch09 리뷰에서 확인: `consensus_responses`는 `_build_and_record()`(내부 헬퍼)
        # 에만 존재하고 공개 `agent_eval()`/`batch_eval()` 시그니처에는 노출되지 않는다
        # (agent_eval(consensus_responses=...)는 TypeError). 아래 경고문이 예전에는
        # "agent_eval의 consensus_responses= 파라미터"를 대안으로 안내했지만, 그 파라미터
        # 자체를 호출자가 쓸 수 없으므로 실재하지 않는 해결책을 가리키고 있었다 — 실제로
        # 동작하는 유일한 경로(EvalMetadata(extra={"consensus": {...}}) 수동 주입, 또는
        # eval_consensus()를 직접 호출)로 안내를 정정한다.
        if consensus is not None:
            import warnings as _w_fa
            _w_fa.warn(
                "batch_eval has consensus=ConsensusConfig(...) set, but "
                "batch_eval does not inject consensus_responses per item, so "
                "consensus evaluation is always skipped. "
                "Compute the ConsensusConfig score yourself via "
                "EvalMetadata(extra={'consensus': {'consensus_score': ...}}), "
                "or call agent_evaluator.gates.gate_f_multiagent.evaluators."
                "eval_consensus() on the batch response list and inject the result.",
                UserWarning,
                stacklevel=2,
            )

        is_async = asyncio.iscoroutinefunction(func)
        sig = inspect.signature(func)

        # alert_rules → per-item on_record 통합
        _effective_on_record = on_record
        if alert_rules:
            _effective_on_record = _make_alert_on_record(alert_rules, on_record)

        # A8: return_format — mutable holder shared between wrapper and wrapper_with_format
        _last_batch_results_holder: list[list[Any]] = [[]]

        # flush_every 카운터 (thread-safe)
        _flush_counter: list[int] = [0]
        _flush_lock = threading.Lock()

        def _maybe_flush_batch() -> None:
            if flush_every is None or flush_every <= 0:
                return
            with _flush_lock:
                _flush_counter[0] += 1
                _should = (_flush_counter[0] % flush_every == 0)
            if _should:
                _mon = monitor if not isinstance(monitor, list) else monitor[0]
                try:
                    _mon.save_to_file("batch_eval_auto")
                except Exception as _fe:
                    logger.debug("batch_eval flush_every save failed (ignored): %s", _fe)

        def _resolve_batch_args(*args, **kwargs):
            """questions / ground_truths / contexts / expected_tools_list 를 함수 인자에서 추출."""
            try:
                bound = sig.bind(*args, **kwargs)
                bound.apply_defaults()
                all_args = dict(bound.arguments)
            except TypeError:
                all_args = {}

            questions: list[str] | None = all_args.get(questions_arg)
            if questions is None:
                param_names = list(sig.parameters.keys())
                questions = all_args.get(param_names[0], []) if param_names else []
            if not isinstance(questions, list):
                questions = list(cast(Any, questions))

            ground_truths: list[str] = all_args.get(ground_truths_arg) or []
            if not isinstance(ground_truths, list):
                ground_truths = list(cast(Any, ground_truths))

            # Gap Q: contexts 리스트 추출 (List[str])
            contexts: list[str] | None = None
            if contexts_arg:
                raw_ctx = all_args.get(contexts_arg)
                if raw_ctx is not None:
                    # M5: string must be wrapped as single-element list, not split char-by-char
                    if isinstance(raw_ctx, str):
                        contexts = [raw_ctx]
                    elif isinstance(raw_ctx, list):
                        contexts = [str(c) for c in raw_ctx]
                    else:
                        contexts = [str(c) for c in raw_ctx]

            # Gap W: expected_tools_list 추출 (List[List[str]])
            expected_tools_list: list[list[str] | None] | None = None
            if expected_tools_arg:
                raw_et = all_args.get(expected_tools_arg)
                if raw_et is not None and isinstance(raw_et, list):
                    # 각 요소는 List[str] 또는 None
                    expected_tools_list = [
                        (list(et) if et is not None else None) for et in raw_et
                    ]

            return (
                [str(q) for q in questions],
                [str(gt) for gt in ground_truths],
                contexts,
                expected_tools_list,
            )

        def _record_batch(
            questions: list[str],
            ground_truths: list[str],
            responses: Any,
            elapsed: float,
            has_error: bool,
            error_msg: str | None,
            batch_uuid: str,
            eval_ctx: _EvalContext | None = None,                           # Gap L
            contexts: list[str] | None = None,                              # Gap Q
            expected_tools_list: list[list[str] | None] | None = None,  # Gap W
            use_async_judge: bool = False,                # SPEC-006 REQ-4
            async_judge_targets: list[Any] | None = None,  # SPEC-006 REQ-4
        ) -> list[Any]:  # A8: returns list of TaskResult objects
            if not isinstance(responses, list):
                responses = [responses] if responses is not None else []

            n = max(len(questions), 1)
            per_item_time = elapsed / n

            # H2: 길이 불일치 경고 — 디버깅을 돕기 위해 명시적으로 기록
            if isinstance(responses, list) and len(responses) != len(questions):
                logger.debug(
                    "batch_eval: questions(%d) vs responses(%d) length mismatch. "
                    "Items missing a response are treated as an empty string.",
                    len(questions), len(responses),
                )

            # Gap AM: collect results for on_batch_complete
            batch_results: list[Any] = []

            for i, question in enumerate(questions):
                ground_truth = ground_truths[i] if i < len(ground_truths) else ""
                raw_response = responses[i] if i < len(responses) else ""
                # Gap V: task_id_fn 우선, 없으면 prefix+uuid 자동 생성
                if task_id_fn is not None:
                    try:
                        item_task_id = str(task_id_fn(i, question, ground_truth))
                    except Exception as tid_exc:
                        logger.debug("task_id_fn failed (auto-generating): %s", tid_exc)
                        item_task_id = f"{task_id_prefix}_{batch_uuid}_{i:03d}"
                else:
                    item_task_id = f"{task_id_prefix}_{batch_uuid}_{i:03d}"
                item_context = contexts[i] if (contexts and i < len(contexts)) else None  # Gap Q
                item_expected_tools = (                                                   # Gap W
                    expected_tools_list[i]
                    if (expected_tools_list and i < len(expected_tools_list))
                    else None
                )

                tr = _build_and_record(
                    monitor,
                    task_type=task_type,
                    task_id=item_task_id,
                    question=question,
                    ground_truth=ground_truth,
                    context=item_context,
                    expected_tools_from_arg=item_expected_tools,
                    elapsed=per_item_time,
                    raw=raw_response,
                    has_error=has_error and (not responses or i == len(responses) - 1),
                    error_msg=error_msg if has_error else None,
                    model_name=model_name,
                    framework=framework,
                    score_fn=score_fn,
                    completion_fn=completion_fn,
                    eval_ctx=eval_ctx,  # Gap L: 배치 공통 eval_ctx 전달
                    on_record=_effective_on_record,
                    on_error=on_error,
                    # H3: forward per-call params (parity with agent_eval wrappers)
                    enable_llm_judge=_effective_enable_llm_judge,
                    judge_model=_effective_judge_model,
                    judge_criteria=_effective_judge_criteria,
                    judge_sample_rate=_effective_judge_sample_rate,
                    judge_escalation_model=_effective_judge_escalation_model,
                    judge_escalation_threshold=_effective_judge_escalation_threshold,
                    judge_budget_per_day=_effective_judge_budget_per_day,
                    judge_budget_storage_path=_effective_judge_budget_storage_path,
                    judge_max_context_chars=_effective_judge_max_context_chars,
                    judge_seed=_effective_judge_seed,
                    judge_transport=_effective_judge_transport,
                    security_mode=_effective_security_mode,
                    allowed_tools=_effective_allowed_tools,
                    restricted_tools=_effective_restricted_tools,
                    security_sample_rate=_effective_security_sample_rate,
                    enable_hallucination=enable_hallucination_detection,
                    auto_detect_framework=True,
                    custom_parser=custom_parser,
                    enable_anomaly_detection=enable_anomaly_detection,
                    allow_duplicate_task_ids=True,
                    instructions=instructions,
                    loop_detection=loop_detection,
                    goal_alignment=goal_alignment,
                    fault_tolerance=fault_tolerance,
                    plan_tracking=plan_tracking,
                    sla=sla,
                    threat_severity=threat_severity,
                    efficiency=efficiency,
                    state_consistency=state_consistency,
                    deadlock=deadlock,
                    observability=observability,
                    consensus=consensus,
                    scope=scope,
                    context_retention=context_retention,
                    explainability=explainability,
                    subtask_tracking=subtask_tracking,
                    propagation=propagation,
                    context_retention_text=item_context if context_retention is not None else None,
                    agent_role=agent_role,
                    graceful_degradation=graceful_degradation,
                    compliance=compliance,
                    resource_budget=resource_budget,
                    conflict_resolution=conflict_resolution,
                    tool_parameter_safety=tool_parameter_safety,
                    knowledge_retention=knowledge_retention,
                    retry_consistency=retry_consistency,
                    error_diagnosis=error_diagnosis,
                    idempotency=idempotency,
                    threat_response=threat_response,
                    context_window=context_window,
                    latency_attribution=latency_attribution,
                    # SPEC-006 REQ-4: 옵트인 동시 judge 처리 배선
                    use_async_judge=use_async_judge,
                    async_judge_targets=async_judge_targets,
                )
                if tr is not None:
                    batch_results.append(tr)
                # Gap I: on_batch_progress — 항목별 진행률 콜백
                if on_batch_progress is not None:
                    try:
                        on_batch_progress(i + 1, n)
                    except Exception as _pe:
                        logger.debug("on_batch_progress callback failed (ignored): %s", _pe)

            # Gap AM: on_batch_complete 콜백
            if on_batch_complete is not None and batch_results:
                try:
                    on_batch_complete(batch_results)
                except Exception as e:
                    logger.debug("on_batch_complete callback failed: %s", e)

            return batch_results  # A8: return task results list to wrapper

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            if sample_rate < 1.0 and random.random() > sample_rate:
                return func(*args, **kwargs)
            questions, ground_truths, contexts, expected_tools_list = _resolve_batch_args(*args, **kwargs)
            batch_uuid = uuid.uuid4().hex[:8]
            start = time.perf_counter()
            has_error = False
            error_msg: str | None = None
            responses: Any = None
            eval_ctx, _ctx_token = _push_ctx()  # Gap L

            # A1: _item_failures 리스트 초기화 (concurrent 실행 시 개별 실패 추적)
            _item_failures: list[dict[str, Any]] = []

            try:
                # concurrency>0: 항목별 병렬 실행 (asyncio.gather for async, ThreadPoolExecutor for sync)
                # async 경로와 동일하게 questions_arg in kwargs 조건 추가 — positional 호출 시 TypeError 방지
                if concurrency > 0 and not is_async and questions_arg in kwargs and len(questions) > 0:
                    import concurrent.futures as _futures_mod
                    _max_w = concurrency if concurrency > 0 else len(questions)

                    def _call_one_sync(i: int) -> Any:
                        _kw = dict(kwargs)
                        _kw[questions_arg] = [questions[i]]
                        _kw[ground_truths_arg] = [ground_truths[i]] if i < len(ground_truths) else []
                        if contexts_arg and contexts_arg in _kw and isinstance(_kw.get(contexts_arg), list):
                            _kw[contexts_arg] = [contexts[i]] if contexts and i < len(contexts) else []
                        if expected_tools_arg and expected_tools_arg in _kw and isinstance(_kw.get(expected_tools_arg), list):
                            _kw[expected_tools_arg] = [expected_tools_list[i]] if expected_tools_list and i < len(expected_tools_list) else []
                        _r = func(*args, **_kw)
                        return _r[0] if isinstance(_r, list) and _r else _r

                    responses = [None] * len(questions)
                    with _futures_mod.ThreadPoolExecutor(max_workers=_max_w) as _ex:
                        _fmap = {_ex.submit(_call_one_sync, _i): _i for _i in range(len(questions))}
                        for _fut in _futures_mod.as_completed(_fmap):
                            _idx = _fmap[_fut]
                            try:
                                # A1: item_timeout — 개별 아이템 타임아웃
                                _item_wait = item_timeout if item_timeout is not None else timeout
                                responses[_idx] = _fut.result(timeout=_item_wait) if _item_wait else _fut.result()
                            except Exception as _fe:
                                responses[_idx] = ""
                                if not has_error:
                                    has_error = True
                                    error_msg = str(_fe)
                                # A1: 개별 아이템 실패 추적
                                _item_failures.append({
                                    "index": _idx,
                                    "question": questions[_idx] if _idx < len(questions) else "",
                                    "error": _fe,
                                })
                                if on_item_error is not None:
                                    try:
                                        on_item_error(
                                            _idx,
                                            questions[_idx] if _idx < len(questions) else "",
                                            _fe,
                                        )
                                    except Exception as _oie_exc:
                                        logger.debug("on_item_error callback failed (ignored): %s", _oie_exc)
                elif timeout is not None:  # Gap X: 배치 전체 timeout
                    import concurrent.futures as _futures_mod2
                    with _futures_mod2.ThreadPoolExecutor(max_workers=1) as _ex:
                        try:
                            responses = _ex.submit(func, *args, **kwargs).result(timeout=timeout)
                        except _futures_mod2.TimeoutError:
                            raise TimeoutError(f"batch exceeded {timeout}s")
                else:
                    responses = func(*args, **kwargs)
                return responses
            except Exception as exc:
                has_error = True
                error_msg = str(exc)
                raise
            finally:
                elapsed = time.perf_counter() - start
                _pop_ctx(_ctx_token)  # Gap L
                # A1: wrapper._last_failures 저장 (concurrent 실패 목록)
                wrapper._last_failures = list(_item_failures)  # type: ignore[attr-defined]
                try:
                    # SPEC-006 REQ-4: concurrent_judge=True (옵트인)면 judge 대상을 적재해뒀다가
                    # asyncio.gather 기반으로 동시 처리한다. 기본값(False)은 기존과 동일하게
                    # _record_batch() 내부에서 항목별 순차 judge 처리(record_task 동기 호출).
                    _sync_async_judge_targets: list[Any] = []
                    _batch_task_results = _record_batch(
                        questions, ground_truths, responses,
                        elapsed, has_error, error_msg, batch_uuid,
                        eval_ctx=eval_ctx,
                        contexts=contexts,
                        expected_tools_list=expected_tools_list,
                        use_async_judge=concurrent_judge,
                        async_judge_targets=_sync_async_judge_targets if concurrent_judge else None,
                    )
                    if concurrent_judge and _sync_async_judge_targets:
                        try:
                            asyncio.run(_process_async_judge_targets(_sync_async_judge_targets))
                        except RuntimeError as _loop_exc:
                            # 이미 실행 중인 이벤트 루프 안에서 호출된 경우(드묾) — 동시 처리를
                            # 생략하고 조용히 무시한다 (judge 결과 없이도 나머지 기록은 정상 완료됨).
                            logger.debug(
                                "SPEC-006: concurrent_judge asyncio.run failed (ignored): %s", _loop_exc
                            )
                    wrapper._last_task_results = _batch_task_results or []  # type: ignore[attr-defined]
                    _last_batch_results_holder[0] = _batch_task_results or []  # A8: shared holder
                    _maybe_flush_batch()
                except Exception as rec_exc:
                    logger.debug("batch_eval: record failed: %s", rec_exc)
                    wrapper._last_task_results = []  # type: ignore[attr-defined]
                    _last_batch_results_holder[0] = []  # A8: shared holder reset

        # A8: return_format 후처리 래퍼
        _original_wrapper = wrapper
        if return_format in ("tuple", "dataframe"):
            @functools.wraps(func)
            def wrapper_with_format(*args, **kwargs):  # type: ignore[misc]
                _resp = _original_wrapper(*args, **kwargs)
                _trs = _last_batch_results_holder[0]  # A8: use shared holder
                if return_format == "tuple":
                    return (_resp, _trs)
                elif return_format == "dataframe":
                    try:
                        import pandas as pd
                        _rows = []
                        for _tr in _trs:
                            _tu = getattr(_tr, "tokens_used", None) or {}
                            _rows.append({
                                "task_id":          getattr(_tr, "task_id", ""),
                                "task_type":        getattr(_tr, "task_type", ""),
                                "success":          getattr(_tr, "success", None),
                                "accuracy_score":   getattr(_tr, "accuracy_score", None),
                                "completion_score": getattr(_tr, "completion_score", None),
                                "execution_time":   getattr(_tr, "execution_time", None),
                                "errors":           getattr(_tr, "errors", []),
                                # D3: 추가 필드
                                "tokens_total":     _tu.get("total") if isinstance(_tu, dict) else None,
                                "tokens_input":     _tu.get("input") if isinstance(_tu, dict) else None,
                                "tokens_output":    _tu.get("output") if isinstance(_tu, dict) else None,
                                "framework":        getattr(_tr, "framework", None) or (_tu.get("model") if isinstance(_tu, dict) else None),
                                "tool_call_count":  len(getattr(_tr, "tool_calls", None) or []),
                                "has_error":        bool(getattr(_tr, "errors", None)),
                                "attempts":         getattr(_tr, "attempts", 1),
                                "timestamp":        getattr(_tr, "timestamp", ""),
                                "response":         str(getattr(_tr, "response", ""))[:200],
                            })
                        return pd.DataFrame(_rows)
                    except ImportError:
                        logger.warning(
                            "return_format='dataframe' requires pandas "
                            "(pip install pandas). Returning raw list instead."
                        )
                        return _resp
                return _resp
            wrapper_with_format._last_failures = []  # type: ignore[attr-defined]
            wrapper_with_format._last_task_results = []  # type: ignore[attr-defined]
            wrapper = wrapper_with_format  # type: ignore[assignment]

        wrapper._last_failures = []  # type: ignore[attr-defined]  # A1: 초기화 (첫 호출 전 속성 존재 보장)
        wrapper._last_task_results = []  # type: ignore[attr-defined]  # A8: 초기화

        @functools.wraps(func)
        async def async_wrapper(*args, **kwargs):
            if sample_rate < 1.0 and random.random() > sample_rate:
                return await func(*args, **kwargs)
            questions, ground_truths, contexts, expected_tools_list = _resolve_batch_args(*args, **kwargs)
            batch_uuid = uuid.uuid4().hex[:8]
            start = time.perf_counter()
            has_error = False
            error_msg: str | None = None
            responses: Any = None
            eval_ctx, _ctx_token = _push_ctx()  # Gap L

            try:
                if concurrency > 0 and questions_arg in kwargs and len(questions) > 0:
                    # concurrency>0: 항목별 병렬 실행 — asyncio.gather
                    _sem: asyncio.Semaphore | None = (
                        asyncio.Semaphore(concurrency) if concurrency > 0 else None
                    )

                    async def _call_one(i: int) -> Any:
                        _kw = {**kwargs, questions_arg: [questions[i]]}
                        _kw[ground_truths_arg] = [ground_truths[i]] if i < len(ground_truths) else []
                        if contexts_arg and contexts_arg in _kw and isinstance(_kw.get(contexts_arg), list):
                            _kw[contexts_arg] = [contexts[i]] if contexts and i < len(contexts) else []
                        if expected_tools_arg and expected_tools_arg in _kw and isinstance(_kw.get(expected_tools_arg), list):
                            _kw[expected_tools_arg] = [expected_tools_list[i]] if expected_tools_list and i < len(expected_tools_list) else []
                        # item_timeout 우선, 없으면 배치 전체 timeout 사용
                        _item_wait = item_timeout if item_timeout is not None else timeout
                        if _sem:
                            async with _sem:
                                _r = await (
                                    asyncio.wait_for(func(*args, **_kw), timeout=_item_wait)
                                    if _item_wait else func(*args, **_kw)
                                )
                        else:
                            _r = await (
                                asyncio.wait_for(func(*args, **_kw), timeout=_item_wait)
                                if _item_wait else func(*args, **_kw)
                            )
                        return _r[0] if isinstance(_r, list) and _r else _r

                    gathered = await asyncio.gather(
                        *[_call_one(i) for i in range(len(questions))],
                        return_exceptions=True,
                    )
                    responses = []
                    for _i, _r in enumerate(gathered):
                        if isinstance(_r, BaseException):
                            responses.append("")
                            if not has_error:
                                has_error = True
                                error_msg = str(_r)
                            if on_item_error is not None:
                                try:
                                    on_item_error(
                                        _i,
                                        questions[_i] if _i < len(questions) else "",
                                        _r,
                                    )
                                except Exception as _oie_exc:
                                    logger.debug("on_item_error callback failed (ignored): %s", _oie_exc)
                        else:
                            responses.append(_r)
                elif timeout is not None:  # Gap X: 비동기 배치 timeout (순차)
                    responses = await asyncio.wait_for(func(*args, **kwargs), timeout=timeout)
                else:
                    responses = await func(*args, **kwargs)
                return responses
            except Exception as exc:
                has_error = True
                error_msg = str(exc)
                raise
            finally:
                elapsed = time.perf_counter() - start
                _pop_ctx(_ctx_token)  # Gap L
                try:
                    # SPEC-006 REQ-4: concurrent_judge=True (옵트인)면 judge 대상을 적재해뒀다가
                    # asyncio.gather 기반으로 동시 처리한다. 기본값(False)은 기존과 동일하게
                    # _record_batch() 내부에서 항목별 순차 judge 처리(record_task 동기 호출).
                    _async_judge_targets_batch: list[Any] = []
                    # H2: store return value so _last_task_results is populated for async too
                    _async_batch_task_results = _record_batch(
                        questions, ground_truths, responses,
                        elapsed, has_error, error_msg, batch_uuid,
                        eval_ctx=eval_ctx,
                        contexts=contexts,
                        expected_tools_list=expected_tools_list,
                        use_async_judge=concurrent_judge,
                        async_judge_targets=_async_judge_targets_batch if concurrent_judge else None,
                    )
                    if concurrent_judge and _async_judge_targets_batch:
                        await _process_async_judge_targets(_async_judge_targets_batch)
                    async_wrapper._last_task_results = _async_batch_task_results or []  # type: ignore[attr-defined]
                    _last_batch_results_holder[0] = _async_batch_task_results or []
                    _maybe_flush_batch()
                except Exception as rec_exc:
                    logger.debug("batch_eval (async): record failed: %s", rec_exc)
                    async_wrapper._last_task_results = []  # type: ignore[attr-defined]
                    _last_batch_results_holder[0] = []

        async_wrapper._last_task_results = []  # type: ignore[attr-defined]  # H2: initialize before first call

        # M4: return_format 후처리 — async 함수에도 tuple/dataframe 지원
        _original_async_wrapper = async_wrapper
        if is_async and return_format in ("tuple", "dataframe"):
            @functools.wraps(func)
            async def async_wrapper_with_format(*args, **kwargs):  # type: ignore[misc]
                _resp = await _original_async_wrapper(*args, **kwargs)
                _trs = _last_batch_results_holder[0]
                if return_format == "tuple":
                    return (_resp, _trs)
                elif return_format == "dataframe":
                    try:
                        import pandas as pd
                        _rows = []
                        for _tr in _trs:
                            _tu = getattr(_tr, "tokens_used", None) or {}
                            _rows.append({
                                "task_id":          getattr(_tr, "task_id", ""),
                                "task_type":        getattr(_tr, "task_type", ""),
                                "success":          getattr(_tr, "success", None),
                                "accuracy_score":   getattr(_tr, "accuracy_score", None),
                                "completion_score": getattr(_tr, "completion_score", None),
                                "execution_time":   getattr(_tr, "execution_time", None),
                                "errors":           getattr(_tr, "errors", []),
                            })
                        return pd.DataFrame(_rows)
                    except ImportError:
                        logger.warning(
                            "return_format='dataframe' requires pandas. Returning raw list instead."
                        )
                        return _resp
                return _resp
            async_wrapper_with_format._last_task_results = []  # type: ignore[attr-defined]
            async_wrapper = async_wrapper_with_format  # type: ignore[assignment]

        return async_wrapper if is_async else wrapper

    return decorator


# ---------------------------------------------------------------------------
# eval_context — agent_eval 컨텍스트 매니저 모드 전용 클래스
# agent_eval(monitor, question="Q") as ctx: 패턴으로도 동일하게 사용 가능.
# ---------------------------------------------------------------------------
# eval_context — 컨텍스트 매니저 방식 평가 (데코레이터 불가 코드용)
# ---------------------------------------------------------------------------

class eval_context:
    """데코레이터를 적용할 수 없는 코드에 대한 컨텍스트 매니저 방식 평가.

    외부 라이브러리 함수, lambda, 동적 호출 등에서 ``@agent_eval`` 과 동일한
    평가를 수행한다. ``with`` 블록 내에서 ``ctx.response`` 를 설정하면 ``__exit__``
    시점에 ``TaskResult`` 가 생성·기록된다. 동기·비동기 모두 지원한다.

    ``get_eval_ctx()`` 를 통한 메타데이터 주입도 ``with`` 블록 내에서 동일하게 동작한다.

    Args:
        monitor: :class:`~agent_evaluator.PerformanceMonitor` 인스턴스.
        task_type: Task 유형 (기본: ``"qa"``).
        question: 평가할 질문 문자열.
        ground_truth: 정답 문자열 (기본: ``""``).
        context: RAG context 문자열. 지정 시 HallucinationDetector 에 전달.
        expected_tools: expected tool 목록. ToolSelectionTracker F1 계산에 사용.
        framework: 프레임워크 식별자 (기본: ``"native"``).
        model_name: LLM 모델명.
        task_id: task_id 를 직접 지정. ``None`` 이면 ``{prefix}_{uuid8}`` 자동 생성.
        task_id_prefix: 자동 생성 task_id 접두어 (기본: ``"eval"``).
        score_fn: 커스텀 accuracy 계산 함수 ``(response, gt) -> float``.
        completion_fn: 커스텀 completion 계산 함수.
        on_record: 기록 후 호출되는 콜백 ``(task_result) -> None``.
        timeout: ``with`` 블록 최대 허용 시간(초). 초과 시 ``has_error=True`` 로 기록됨.
            실제 코드 실행을 중단하지는 않고 결과를 오류로 표시한다.

    Attributes:
        response: ``with`` 블록 내에서 설정할 응답 문자열 또는 LLM 응답 객체.
            ``None`` 이면 빈 문자열로 처리된다.

    Examples::

        # 기본 사용
        with eval_context(monitor, task_type="qa",
                          question="한국의 수도는?", ground_truth="서울") as ctx:
            ctx.response = third_party_llm.call("한국의 수도는?")

        # get_eval_ctx() 메타데이터 주입 병행
        with eval_context(monitor, task_type="tool_use", question=q) as ctx:
            result = external_agent.run(q)
            ctx.response = result["output"]
            ec = get_eval_ctx()
            if ec:
                ec.framework = "langchain"
                ec.chain_steps = parse_steps(result)

        # 비동기
        async with eval_context(monitor, task_type="qa", question=q) as ctx:
            ctx.response = await async_llm.call(q)
    """

    def __init__(
        self,
        monitor: Union[PerformanceMonitor, list[PerformanceMonitor]],
        task_type: str = "qa",
        *,
        question: str = "",
        ground_truth: str = "",
        context: str | None = None,
        expected_tools: list[str] | None = None,
        framework: str = "native",
        model_name: str = "",
        task_id: str | None = None,
        task_id_prefix: str = "eval",
        task_id_fn: Callable | None = None,  # Gap AS
        score_fn: Callable | None = None,
        completion_fn: Callable | None = None,
        on_record: Callable | None = None,
        on_error: Callable | None = None,      # (task_result) → None — 오류 시 호출
        alert_rules: list[Any] | None = None,  # SimpleTaskAlertRule 리스트
        sample_rate: float = 1.0,  # Gap R: 컨텍스트 매니저 수준 샘플링
        enabled: bool = True,       # Gap R: 컨텍스트 매니저 수준 활성화
        timeout: float | None = None,  # with 블록 최대 허용 시간(초); 초과 시 has_error=True 기록
        auto_task_id: bool = False,       # A8: True이면 UUID prefix를 "auto"로 변경 (명시적 자동 생성)
        ttft_seconds: float | None = None,  # E4: 외부에서 측정한 TTFT 값 직접 주입 (chunk_step 없이 사용)
    ) -> None:
        self._monitor = monitor
        self._task_type = task_type
        self._context = context
        self._expected_tools = expected_tools
        self._framework = framework
        self._model_name = model_name
        self._score_fn = score_fn
        self._completion_fn = completion_fn
        self._on_error = on_error
        # alert_rules → on_record 통합
        if alert_rules:
            self._on_record = _make_alert_on_record(alert_rules, on_record)
        else:
            self._on_record = on_record
        self._sample_rate = sample_rate
        self._enabled = enabled
        # Gap AS: task_id priority: task_id > task_id_fn > auto
        # A8: auto_task_id=True이면 "auto_{uuid8}" prefix 사용
        if task_id is not None:
            if auto_task_id:
                logger.warning(
                    "auto_task_id=True was set but task_id=%r is present, so task_id is used",
                    task_id,
                )
            self._task_id = task_id
            self._task_id_fn: Callable | None = None
        elif task_id_fn is not None:
            self._task_id_fn = task_id_fn
            self._task_id: str | None = None  # will be set in __enter__
        else:
            # A8: auto_task_id=True이면 "auto_{uuid8}", False이면 기존 "{prefix}_{uuid8}"
            if auto_task_id:
                self._task_id = f"auto_{uuid.uuid4().hex[:8]}"
            else:
                self._task_id = f"{task_id_prefix}_{uuid.uuid4().hex[:8]}"
            self._task_id_fn = None
        self._task_id_prefix = task_id_prefix

        # Gap K: 공개 속성 — with 블록 내에서 자유롭게 재설정 가능
        self.question: str = question
        self.ground_truth: str = ground_truth
        self.response: Any = None          # 사용자가 with 블록 내에서 설정

        self._timeout = timeout
        self._start: float = 0.0
        self._eval_ctx: _EvalContext | None = None
        self._ctx_token: Any = None
        self._skip: bool = False  # Gap R: True 이면 __exit__ 에서 기록 생략
        # A4: nested depth 추적
        self._depth_val: int = 1
        self._prev_depth_token: Any = None
        # A2: chunk-level streaming metrics
        self._chunk_steps: list[dict[str, Any]] = []
        # G1: 첫 청크 TTFT (None = 미기록); E4: 외부 주입값 있으면 사전 설정
        self._ttft_seconds: float | None = ttft_seconds

    def chunk_step(self, content: str = "", metadata: dict[str, Any] | None = None) -> eval_context:
        """스트리밍 응답의 청크 단위 메트릭을 기록한다 (A2).

        ``with eval_context(...)`` 블록 내에서 스트리밍 청크마다 호출한다.
        ``__exit__`` 시점에 ``extra["streaming_steps"]``, ``extra["chunk_count"]``,
        ``extra["total_chunk_chars"]`` 로 자동 저장된다.

        Args:
            content: 청크 내용 문자열.
            metadata: 청크별 추가 메타데이터 (선택).

        Returns:
            self (method chaining 지원).

        Example::

            with eval_context(monitor, "qa", question=q) as ctx:
                for chunk in streaming_llm.stream(q):
                    ctx.chunk_step(content=chunk.text, metadata={"tokens": chunk.token_count})
                    ctx.response = (ctx.response or "") + chunk.text
        """
        _elapsed = time.perf_counter() - self._start if self._start else 0.0
        # G1: 첫 청크 → TTFT 자동 기록
        if not self._chunk_steps and self._ttft_seconds is None:
            self._ttft_seconds = _elapsed
        step: dict[str, Any] = {
            "index": len(self._chunk_steps),
            "content_length": len(content),
            "timestamp": _elapsed,
        }
        if metadata:
            step.update(metadata)
        self._chunk_steps.append(step)
        return self

    def add_step(
        self,
        step_name: str,
        duration_s: float | None = None,
        step_type: str = "step",
        success: bool = True,
        output: str | None = None,
    ) -> eval_context:
        """현재 스텝을 chain_steps에 추가한다 (Item X).

        스트리밍 청크 기록과 달리 이름 있는 파이프라인 스텝(retrieval, ranking,
        generation 등)을 명시적으로 기록할 때 사용한다.
        ``__exit__`` 시점에 ``extra["chain_steps"]`` 로 자동 저장된다.

        Args:
            step_name: 스텝 이름 (예: ``"retrieval"``, ``"generation"``).
            duration_s: 스텝 실행 시간(초). ``None`` 이면 ``0.0`` 으로 기록.
            step_type: 스텝 타입 (``"retrieval"`` / ``"ranking"`` / ``"generation"`` /
                ``"tool_call"`` 등).
            success: 스텝 성공 여부.
            output: 스텝 출력 결과 (최대 200자 자동 절단).

        Returns:
            self (method chaining 지원).

        Example::

            with eval_context(monitor, "qa", question=q) as ctx:
                ctx.add_step("retrieval", duration_s=0.3, step_type="retrieval")
                ctx.add_step("ranking", duration_s=0.1, step_type="ranking")
                ctx.add_step("generation", duration_s=1.2, step_type="generation")
                ctx.response = llm.generate(q)
        """
        if not hasattr(self, "_named_steps"):
            self._named_steps: list[dict[str, Any]] = []
        step: dict[str, Any] = {
            "name": step_name,
            "type": step_type,
            "success": success,
            "execution_time": duration_s if duration_s is not None else 0.0,
        }
        if output is not None:
            step["output"] = str(output)[:200]
        self._named_steps.append(step)
        # eval_ctx의 chain_steps에도 반영 (주입 가능한 경우)
        if self._eval_ctx is not None:
            existing = getattr(self._eval_ctx, "chain_steps", None) or []
            self._eval_ctx.chain_steps = list(existing) + [step]
        return self

    @property
    def depth(self) -> int:
        """현재 중첩 깊이 (1 = 최상위).

        ``with eval_context(...)`` 블록 내에서 호출하면 몇 겹으로 중첩됐는지 반환한다.
        ``contextvars.Token`` 기반으로 동시 코루틴에서도 정확히 동작한다.

        Example::

            with eval_context(monitor, "qa", question=q) as ctx:
                assert ctx.depth == 1
                with eval_context(monitor, "qa", question=q2) as inner:
                    assert inner.depth == 2
        """
        return getattr(self, "_depth_val", 1)

    # --- sync ---

    def __enter__(self) -> eval_context:
        # Gap R: enabled / sample_rate 체크 — skip 이면 ctx push 도 생략
        if not self._enabled or (self._sample_rate < 1.0 and random.random() > self._sample_rate):
            self._skip = True
            return self
        # Gap AS: task_id_fn 지연 평가
        if self._task_id is None and self._task_id_fn is not None:
            try:
                self._task_id = str(self._task_id_fn())
            except Exception:
                self._task_id = f"eval_{uuid.uuid4().hex[:8]}"
        self._start = time.perf_counter()
        self._eval_ctx, self._ctx_token = _push_ctx()
        # A4: 중첩 깊이 업데이트
        self._prev_depth_token = _NEST_DEPTH.set(_NEST_DEPTH.get() + 1)
        self._depth_val = _NEST_DEPTH.get()
        # G2: 중첩 깊이 과다 경고
        if self._depth_val > MAX_NESTING_DEPTH:
            import warnings
            warnings.warn(
                f"eval_context nesting depth {self._depth_val} exceeds MAX_NESTING_DEPTH={MAX_NESTING_DEPTH}. "
                "context may leak.",
                ResourceWarning,
                stacklevel=3,
            )
        return self

    def __exit__(
        self,
        exc_type: Any,
        exc_val: Any,
        exc_tb: Any,
    ) -> bool:
        # Gap R: skip 이면 기록 없이 반환
        if self._skip:
            return False
        elapsed = time.perf_counter() - self._start
        _pop_ctx(self._ctx_token)
        # A4: 중첩 깊이 복원
        if self._prev_depth_token is not None:
            try:
                _NEST_DEPTH.reset(self._prev_depth_token)
            except Exception:
                pass
        # timeout 초과 시 TimeoutError 로 처리 (실제 중단은 불가, 기록 수준 처리)
        if self._timeout is not None and elapsed > self._timeout and exc_type is None:
            has_error = True
            error_msg = f"eval_context exceeded timeout of {self._timeout}s (elapsed={elapsed:.2f}s)"
        else:
            has_error = exc_type is not None
            error_msg = str(exc_val) if exc_val is not None else None
        # Safety fallback for task_id (should not happen normally)
        task_id = self._task_id or f"{self._task_id_prefix}_{uuid.uuid4().hex[:8]}"
        # A2: chunk-level streaming metrics → extra 필드에 저장
        _extra_override: dict[str, Any] | None = None
        if self._chunk_steps:
            _extra_override = {
                "streaming_steps": self._chunk_steps,
                "chunk_count": len(self._chunk_steps),
                "total_chunk_chars": sum(s.get("content_length", 0) for s in self._chunk_steps),
            }
        # Item X: add_step() 으로 추가된 named steps → extra["chain_steps"] 에 저장
        _named_steps = getattr(self, "_named_steps", None)
        if _named_steps:
            if _extra_override is None:
                _extra_override = {}
            _extra_override["chain_steps"] = _named_steps
        _build_and_record(
            self._monitor,
            task_type=self._task_type,
            task_id=task_id,
            question=self.question,        # Gap K: 블록 내 재설정 반영
            ground_truth=self.ground_truth,  # Gap K
            context=self._context,
            expected_tools_from_arg=self._expected_tools,
            elapsed=elapsed,
            raw=self.response,
            has_error=has_error,
            error_msg=error_msg,
            model_name=self._model_name,
            framework=self._framework,
            score_fn=self._score_fn,
            completion_fn=self._completion_fn,
            eval_ctx=self._eval_ctx,
            on_record=self._on_record,
            on_error=self._on_error,
            extra_override=_extra_override,
        )
        # G1: TTFT 자동 기록 — 첫 청크가 있었던 경우 latency_tracker.track_ttft() 호출
        if self._ttft_seconds is not None:
            _monitors = self._monitor if isinstance(self._monitor, list) else [self._monitor]
            for _m in _monitors:
                try:
                    _lt = getattr(_m, "latency_tracker", None)
                    if _lt is not None and hasattr(_lt, "track_ttft"):
                        _lt.track_ttft(task_id, self._ttft_seconds,
                                       task_type=self._task_type)
                except Exception as _ttft_exc:
                    import logging as _logging
                    _logging.getLogger(__name__).debug(
                        "TTFT track_ttft failed (ignored): %s", _ttft_exc)
        return False  # 예외를 억제하지 않음

    # --- async ---

    async def __aenter__(self) -> eval_context:
        return self.__enter__()

    async def __aexit__(
        self,
        exc_type: Any,
        exc_val: Any,
        exc_tb: Any,
    ) -> bool:
        return self.__exit__(exc_type, exc_val, exc_tb)


# ---------------------------------------------------------------------------
# 항목 E: _ContextShortcut — EvalDecorator.context 속성 양방향 호출 지원
# ---------------------------------------------------------------------------

class _ContextShortcut:
    """EvalDecorator.context 속성 — ``with eval.context(...)`` 와 ``with eval.context as ctx:`` 모두 지원.

    두 가지 사용 패턴을 지원한다::

        # 파라미터 전달 후 컨텍스트 매니저로 사용
        with eval.context(task_type="qa", timeout=5.0) as ctx:
            ctx.response = agent(question)

        # 기본값으로 즉시 컨텍스트 매니저로 사용
        with eval.context as ctx:
            ctx.response = agent(question)

        # 데코레이터 반환 패턴 (기존 호환)
        ctx_mgr = eval.context(task_type="qa")
        with ctx_mgr as ctx:
            ctx.response = agent(question)
    """

    def __init__(self, eval_dec: EvalDecorator) -> None:
        self._eval_dec = eval_dec
        self._ctx: eval_context | None = None

    def __call__(self, task_type: str | None = None, **kwargs) -> eval_context:
        """``with eval.context(task_type="qa", ...) as ctx:`` 형태 지원."""
        ctx_defaults = {
            "framework": self._eval_dec._defaults.get("framework", "native"),
            "model_name": self._eval_dec._defaults.get("model_name", ""),
            "sample_rate": self._eval_dec._defaults.get("sample_rate", 1.0),
            "enabled": self._eval_dec._defaults.get("enabled", True),
            "score_fn": self._eval_dec._defaults.get("score_fn"),
            "completion_fn": self._eval_dec._defaults.get("completion_fn"),
            "on_record": self._eval_dec._defaults.get("on_record"),
            "on_error": self._eval_dec._defaults.get("on_error"),
            "alert_rules": self._eval_dec._defaults.get("alert_rules"),
            "timeout": self._eval_dec._defaults.get("timeout"),
        }
        merged: dict[str, Any] = {k: v for k, v in ctx_defaults.items() if v is not None or k in ("framework", "model_name")}
        merged.update(kwargs)
        _task_type = task_type if task_type is not None else self._eval_dec._defaults.get("task_type", "qa")
        return eval_context(self._eval_dec._monitor, _task_type, **merged)

    def __enter__(self) -> eval_context:
        """``with eval.context as ctx:`` 형태 (task_type은 defaults 사용)."""
        self._ctx = self.__call__()
        return self._ctx.__enter__()

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        if self._ctx is not None:
            return self._ctx.__exit__(exc_type, exc_val, exc_tb)
        return False


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# D1: _ShortcutCallable — EvalDecorator 단축 속성에서 파라미터 전달 지원
# ---------------------------------------------------------------------------

class _ShortcutCallable:
    """EvalDecorator 단축 속성(.qa, .rag 등)의 반환 타입 (D1).

    두 가지 사용 패턴을 모두 지원한다::

        @eval.qa                          # 기존: 파라미터 없이 직접 데코레이터
        def agent(question, ground_truth=""): ...

        @eval.qa(score_fn=my_score)       # 신규: 파라미터 전달 후 데코레이터
        def agent(question, ground_truth=""): ...
    """

    def __init__(self, eval_dec: EvalDecorator, task_type: str, **base_kwargs: Any) -> None:
        self._eval_dec = eval_dec
        self._task_type = task_type
        self._base_kwargs = base_kwargs

    def __call__(self, func_or_none=None, **extra_kwargs):
        """단일 함수(direct decorator) 또는 kwargs(파라미터 전달) 처리."""
        if func_or_none is not None and callable(func_or_none):
            # @eval.qa 형태 — 함수를 직접 전달 받음
            merged = {**self._base_kwargs}
            return self._eval_dec(self._task_type, **merged)(func_or_none)
        # @eval.qa(score_fn=...) 형태 — kwargs를 받고 데코레이터 반환
        if func_or_none is not None:
            # 위치 인자가 함수가 아닌 경우 (오용 방지)
            raise TypeError(
                f"The first argument to @eval.{self._task_type} must be a function. "
                f"Pass parameters as keywords: @eval.{self._task_type}(score_fn=...)"
            )
        merged = {**self._base_kwargs, **extra_kwargs}

        def decorator(func: Callable) -> Callable:
            return self._eval_dec(self._task_type, **merged)(func)

        return decorator

    def __repr__(self) -> str:
        return f"_ShortcutCallable(task_type={self._task_type!r})"


# ---------------------------------------------------------------------------
# EvalDecorator — 팩토리 패턴 (Gap N): 공통 설정 한 번만 지정
# ---------------------------------------------------------------------------

class EvalDecorator:
    """공통 설정(monitor, framework, model_name 등)을 한 번만 지정하고
    여러 함수에 재사용하는 데코레이터 팩토리.

    동일한 ``PerformanceMonitor`` 와 공통 파라미터를 공유하는 에이전트 함수가
    많을 때 반복 코드를 줄여 준다.

    Args:
        monitor: 결과를 기록할 :class:`~agent_evaluator.PerformanceMonitor` 인스턴스.
        framework: 기본 프레임워크 식별자 (기본: ``"native"``).
        model_name: 기본 LLM 모델명 (기본: ``""``).
        sample_rate: 기본 평가 실행 비율 (기본: ``1.0``).
        enabled: 기본 활성화 여부 (기본: ``True``).
        score_fn: 기본 커스텀 accuracy 함수.
        completion_fn: 기본 커스텀 completion 함수.
        on_record: 기본 on_record 콜백.
        task_id_prefix: 기본 task_id 접두어 (기본: ``"task"``).

    Examples::

        # 공통 설정 한 번만
        eval = EvalDecorator(monitor, framework="langchain", model_name="gpt-5-nano")

        @eval(task_type="qa")
        def qa_agent(question, ground_truth=""): ...

        @eval(task_type="tool_use", expected_tools_arg="expected")
        def tool_agent(question, expected=None, ground_truth=""): ...

        @eval.with_retry(task_type="qa", max_retries=3)
        def fragile_agent(question, ground_truth=""): ...

        @eval.batch(task_type="qa")
        def batch_agent(questions, ground_truths=None): ...

        @eval.conversation(session_id_arg="sid", max_turns=5)
        def chat(question, sid="s1"): ...
    """

    # agent_eval / agent_eval_with_retry 에 전달 가능한 공통 파라미터
    # NOTE: 새 파라미터 추가 시 agent_eval 시그니처와 함께 이 frozenset도 업데이트 필요  # A5
    _COMMON_PARAMS: frozenset = frozenset({
        "framework", "model_name", "sample_rate", "enabled",
        "on_record", "score_fn", "completion_fn", "task_id_prefix",
        "alert_rules", "flush_every",
        "custom_parser",                  # A9
        "enable_hallucination_detection",  # G4: per-call hallucination detection (EvalDecorator internal)
        "enable_llm_judge",               # E1: per-call LLM Judge (EvalDecorator internal)
        "judge_model",                    # E1: LLM Judge 모델 (EvalDecorator internal)
        "judge_criteria",                 # J1: G-Eval 스타일 커스텀 평가 기준 (EvalDecorator internal)
        "enable_anomaly_detection",       # E1: per-call anomaly detection
        "security",                       # SecurityConfig 통합
        "llm_judge",                      # LLMJudgeConfig 통합
        "timeout",                        # A: 함수 실행 최대 허용 시간(초)
    })
    # batch_eval 이 지원하는 _defaults 파라미터 — _COMMON_PARAMS 초과분 포함
    # NOTE: 새 파라미터 추가 시 batch_eval 시그니처와 함께 이 frozenset도 업데이트 필요  # A5
    _BATCH_PARAMS: frozenset = frozenset({
        "framework", "model_name", "sample_rate", "enabled",
        "on_record", "on_error", "score_fn", "completion_fn",
        "task_id_prefix", "task_id_fn",
        "alert_rules", "flush_every",
        "timeout", "context_arg", "expected_tools_arg",
        "on_batch_progress",  # Gap BA / Gap I
        "on_batch_complete",  # AM: 배치 전체 완료 콜백
        "item_timeout",       # A1: 개별 아이템 타임아웃
        "return_format",      # A8: 반환 형식 (list/tuple/dataframe)
        "streaming_mode",     # G1: 메모리 효율적 스트리밍 모드
        "preset",             # A1: 사전 정의 파라미터 묶음
        # H3: LLM Judge parity with agent_eval
        "enable_llm_judge", "judge_model", "judge_criteria",
        "security",           # SecurityConfig 통합
        "llm_judge",          # LLMJudgeConfig 통합
        "concurrency",        # concurrent execution
        # v0.9.0+: Phase 1 Harness Config
        "instructions", "loop_detection", "goal_alignment", "reproducibility", "fault_tolerance", "plan_tracking",
        # v0.9.1+: 신규 Harness Config
        "sla", "threat_severity", "efficiency", "state_consistency", "deadlock", "observability", "consensus",
        # v0.9.2+: Phase 3 Harness Config
        "scope", "context_retention", "explainability", "subtask_tracking", "propagation",
        # v0.9.3+: Phase 4 Harness Config
        "agent_role", "graceful_degradation", "compliance", "resource_budget", "conflict_resolution",
        # v0.9.4+: Phase 5 Harness Config
        "tool_parameter_safety", "knowledge_retention", "retry_consistency", "error_diagnosis",
        # v0.9.5+: Phase 6 Harness Config
        "idempotency", "threat_response", "context_window", "latency_attribution",
    })
    # conversation_eval 에는 framework/model_name/score_fn/completion_fn 미전달
    _CONV_PARAMS: frozenset = frozenset({
        "sample_rate", "enabled", "alert_rules", "on_session_timeout",  # Gap J
        # A4/D9: 추가 conversation_eval 파라미터
        "on_flush", "on_turn", "session_score_fn", "turn_score_fn",
        "max_turns", "flush_on_error", "max_session_seconds",
        "flush_every",
        "on_error",               # Gap A2: 오류 태스크 기록 후 호출되는 콜백
        "preset",                 # A1: 사전 정의 파라미터 묶음
        "on_record",              # C: 세션 flush 후 마지막 TaskResult에 호출되는 콜백
        "llm_judge",              # LLMJudgeConfig 통합
        # v0.9.0+: Phase 1 Harness Config
        "instructions", "loop_detection", "goal_alignment", "reproducibility",
        "fault_tolerance", "plan_tracking",
        # v0.9.1+: 신규 Harness Config
        "sla", "threat_severity", "efficiency", "state_consistency", "deadlock",
        "observability", "consensus",
        # v0.9.2+: Phase 3 Harness Config
        "scope", "context_retention", "explainability", "subtask_tracking", "propagation",
        # v0.9.3+: Phase 4 Harness Config
        "agent_role", "graceful_degradation", "compliance", "resource_budget", "conflict_resolution",
        # v0.9.4+: Phase 5 Harness Config
        "tool_parameter_safety", "knowledge_retention", "retry_consistency", "error_diagnosis",
        # v0.9.5+: Phase 6 Harness Config
        "idempotency", "threat_response", "context_window", "latency_attribution",
    })

    @classmethod
    def _auto_common_params(cls) -> frozenset:
        """agent_eval 함수 시그니처에서 자동으로 common 파라미터 추출.  # A5

        ``_COMMON_PARAMS`` 와의 동기화를 검증하거나 런타임에 파라미터 목록을
        갱신할 때 사용한다. 예외 시 ``_COMMON_PARAMS`` 를 그대로 반환한다.

        Example::

            params = EvalDecorator._auto_common_params()
            # agent_eval 시그니처에서 monitor / task_type 을 제외한 파라미터 집합 반환
        """
        try:
            sig = inspect.signature(agent_eval)
            return frozenset(sig.parameters.keys()) - {"monitor", "task_type"}
        except Exception:
            return cls._COMMON_PARAMS

    def __init__(
        self,
        monitor: Union[PerformanceMonitor, list[PerformanceMonitor]],
        *,
        framework: Union[FrameworkLiteral, str] = "native",
        model_name: str = "",
        sample_rate: float = 1.0,
        enabled: bool = True,
        score_fn: Callable | None = None,
        completion_fn: Callable | None = None,
        on_record: Callable | None = None,
        on_error: Callable | None = None,      # Gap AK
        task_id_prefix: str = "task",
        # Gap AI: agent_eval 파라미터 기본값 — 반복 지정 불필요
        question_arg: str = "question",
        ground_truth_arg: str = "ground_truth",
        context_arg: str | None = None,
        expected_tools_arg: str | None = None,
        task_id_fn: Callable | None = None,
        timeout: float | None = None,
        alert_rules: list[Any] | None = None,  # SimpleTaskAlertRule 리스트 기본값
        flush_every: int | None = None,         # N 태스크마다 자동 save_to_file
        custom_parser: Callable | None = None,     # A9: framework adapter 전 EvalMetadata 생성
        # H4: 단축 속성에서 자동 전파되는 eval 모드 플래그
        enable_llm_judge: bool = False,
        judge_model: str | None = None,
        judge_criteria: list[str] | None = None,  # J1: G-Eval 스타일 커스텀 평가 기준
        enable_anomaly_detection: bool = False,
        enable_hallucination_detection: bool = False,  # per-call hallucination detection
        enable_hallucination: bool = False,            # legacy alias for enable_hallucination_detection
        security: SecurityConfig | None = None,  # SecurityConfig 통합
        llm_judge: LLMJudgeConfig | None = None,  # LLMJudgeConfig 통합
        # A9: sample_condition — 조건부 샘플링 (args, kwargs) → bool
        sample_condition: Callable | None = None,
    ) -> None:
        self._monitor = monitor
        # Legacy alias: enable_hallucination → enable_hallucination_detection
        if enable_hallucination and not enable_hallucination_detection:
            enable_hallucination_detection = True
        self._defaults: dict[str, Any] = {
            "framework": framework,
            "model_name": model_name,
            "sample_rate": sample_rate,
            "enabled": enabled,
            "score_fn": score_fn,
            "completion_fn": completion_fn,
            "on_record": on_record,
            "on_error": on_error,                 # Gap AK
            "task_id_prefix": task_id_prefix,
            # Gap AI
            "question_arg": question_arg,
            "ground_truth_arg": ground_truth_arg,
            "context_arg": context_arg,
            "expected_tools_arg": expected_tools_arg,
            "task_id_fn": task_id_fn,
            "timeout": timeout,
            "alert_rules": alert_rules,
            "flush_every": flush_every,
            "custom_parser": custom_parser,        # A9
            # H4: eval 모드 플래그
            "enable_anomaly_detection": enable_anomaly_detection,
            "enable_hallucination_detection": enable_hallucination_detection,
            "security": security,
            "llm_judge": llm_judge,
            "sample_condition": sample_condition,
        }

    @property
    def monitor(self) -> Union[PerformanceMonitor, list[PerformanceMonitor]]:
        """기저 :class:`~agent_evaluator.PerformanceMonitor` 인스턴스 반환 (Gap AA).

        ``for_rag()`` / ``for_security()`` 로 생성한 경우에도 동일하게 접근한다.

        Example::

            eval = EvalDecorator.for_rag("results/")
            eval.monitor.save_to_file("rag_results")
        """
        return self._monitor

    def inspect(self) -> dict[str, Any]:
        """현재 EvalDecorator에 적용된 기본값(defaults)을 반환한다 (Item U).

        Returns:
            적용된 파라미터 딕셔너리 (예: ``{"framework": "langchain", "sample_rate": 0.5, ...}``).

        Example::

            eval = EvalDecorator(monitor, framework="langchain", sample_rate=0.5)
            config = eval.inspect()
            # {"framework": "langchain", "sample_rate": 0.5, ...}
        """
        return dict(self._defaults)

    # Item U: 별칭
    get_config = inspect

    def __call__(self, task_type: str = "qa", **kwargs) -> Callable:
        """``@agent_eval`` 데코레이터 반환.

        파라미터 우선순위: 개별 데코레이터 파라미터 > EvalDecorator 기본값(_defaults) > 함수 기본값

        Example::

            @eval(task_type="qa")
            def agent(question, ground_truth=""): ...

            # 개별 파라미터가 EvalDecorator 기본값보다 우선 적용됨
            @eval(task_type="qa", model_name="gpt-4o")  # model_name 재정의
            def agent2(question, ground_truth=""): ...
        """
        merged = {**self._defaults, **kwargs}
        # EvalDecorator 전용 키를 agent_eval 파라미터로 변환
        # A9: sample_condition 추출 (agent_eval에 없으므로 별도 처리)
        _sample_cond = merged.pop("sample_condition", None)
        # enable_hallucination → enable_hallucination_detection
        if merged.pop("enable_hallucination", False):
            merged.setdefault("enable_hallucination_detection", True)
        # enable_llm_judge/judge_model/judge_criteria → llm_judge=LLMJudgeConfig(...)
        _elj = merged.pop("enable_llm_judge", False)
        _jm = merged.pop("judge_model", None)
        _jc = merged.pop("judge_criteria", None)
        if _elj and "llm_judge" not in merged:
            merged["llm_judge"] = LLMJudgeConfig(model=_jm, criteria=_jc)
        # agent_eval이 허용하는 파라미터만 전달 (나머지 EvalDecorator 전용 키 필터링)
        try:
            _ae_sig = inspect.signature(agent_eval)
            _ae_params = set(_ae_sig.parameters.keys()) - {"monitor_or_fn", "task_type"}
            merged = {k: v for k, v in merged.items() if k in _ae_params}
        except Exception:
            pass
        _decorator = agent_eval(self._monitor, task_type, **merged)
        # A9: sample_condition 적용 — False 반환 시 평가 skip (원본 함수 직접 호출)
        if _sample_cond is None:
            return _decorator

        def _sc_decorator(func: Callable) -> Callable:
            _wrapped = _decorator(func)
            @functools.wraps(func)
            def _sc_wrapper(*args, **kw):
                try:
                    _should = bool(_sample_cond(args, kw))
                except Exception:
                    _should = True
                if _should:
                    return _wrapped(*args, **kw)
                return func(*args, **kw)
            return _sc_wrapper

        return _sc_decorator

    def with_retry(self, task_type: str = "qa", **kwargs) -> Callable:
        """``@agent_eval_with_retry`` 데코레이터 반환.

        Example::

            @eval.with_retry(task_type="qa", max_retries=3, retry_on=(ConnectionError,))
            def fragile(question, ground_truth=""): ...
        """
        merged = {**self._defaults, **kwargs}
        # agent_eval이 허용하는 파라미터만 전달 (EvalDecorator 전용 키 필터링)
        try:
            _ae_sig = inspect.signature(agent_eval)
            _ae_params = set(_ae_sig.parameters.keys()) - {"monitor_or_fn", "task_type"}
            merged = {k: v for k, v in merged.items() if k in _ae_params}
        except Exception:
            pass
        return agent_eval_with_retry(self._monitor, task_type, **merged)

    def batch(self, task_type: str = "qa", **kwargs) -> Callable:  # A7: 반환 타입 Callable 명시
        """``@batch_eval`` 데코레이터 반환.

        Example::

            @eval.batch(task_type="qa", task_id_prefix="qa_batch")
            def qa_batch(questions, ground_truths=None): ...
        """
        # batch_eval 은 questions_arg / ground_truths_arg 파라미터 이름이 다름
        # _BATCH_PARAMS 기반 전파: on_error, task_id_fn, timeout, context_arg 등 포함
        batch_defaults = {k: v for k, v in self._defaults.items()
                          if k in self._BATCH_PARAMS and v is not None}
        merged = {**batch_defaults, **kwargs}
        return batch_eval(self._monitor, task_type, **merged)

    def conversation(self, **kwargs) -> Callable:  # A7: 반환 타입 Callable 명시
        """``@conversation_eval`` 데코레이터 반환.

        .. warning::
            ``conversation_eval()``은 단일 ``PerformanceMonitor``만 지원한다
            (``_do_flush()``가 ``stored_monitor.conversation(...)``을 리스트 분기 없이
            직접 호출 — LLM Judge 호출 등 부수효과가 있는 세션 종료 로직이라 단순
            반복 호출로 다중 모니터를 지원하면 Judge가 모니터 수만큼 중복 호출된다).
            ``EvalDecorator(monitor_list)``처럼 ``self._monitor``가 리스트면 이
            메서드는 **첫 번째 모니터에만** 기록한다 — ``.qa``/``.tool_use``/``.batch``와
            달리 나머지 모니터에는 이 대화 데이터가 전혀 기록되지 않는다.

        Example::

            @eval.conversation(session_id_arg="sid", max_turns=5)
            def chat(question, sid="s1"): ...
        """
        conv_defaults = {k: v for k, v in self._defaults.items()
                         if k in self._CONV_PARAMS}
        merged = {**conv_defaults, **kwargs}
        if isinstance(self._monitor, list):
            if len(self._monitor) > 1:
                import warnings as _warnings_conv
                _warnings_conv.warn(
                    "EvalDecorator.conversation() does not support a list of multiple monitors "
                    f"— only the first of {len(self._monitor)} monitors records conversation data, "
                    "the rest are dropped. Build a separate EvalDecorator with a single monitor, or "
                    "call conversation_eval() separately for each monitor.",
                    UserWarning,
                    stacklevel=2,
                )
            _mon = self._monitor[0]
        else:
            _mon = self._monitor
        return conversation_eval(_mon, **merged)

    @property
    def context(self) -> _ContextShortcut:  # 항목 E: 양방향 호출 지원 — with eval.context(...) / with eval.context as ctx
        """``eval_context`` 컨텍스트 매니저 단축 속성 (항목 E).

        두 가지 사용 패턴을 지원한다::

            # 파라미터 지정 (기존 패턴)
            with eval.context(task_type="qa", question=q, ground_truth=gt) as ctx:
                ctx.response = external_fn(q)

            # 파라미터 없이 즉시 컨텍스트 매니저로 사용 (신규 패턴)
            with eval.context as ctx:
                ctx.question = q
                ctx.response = external_fn(q)
        """
        return _ContextShortcut(self)

    @classmethod
    def for_rag(cls, output_dir: str = "results/", **kwargs) -> EvalDecorator:
        """RAG 평가에 최적화된 ``EvalDecorator`` 팩토리 메서드 (Gap S).

        ``PerformanceMonitor.for_rag_evaluation()`` 로 monitor 를 생성하고
        기본값으로 ``framework="native"`` 를 적용한다.
        hallucination 감지가 기본 활성화된다.

        Example::

            eval = EvalDecorator.for_rag("results/")

            @eval(task_type="information_retrieval", context_arg="ctx")
            def rag_agent(question, ctx="", ground_truth=""): ...
        """
        import warnings as _warnings
        _warnings.warn(
            "EvalDecorator.for_rag() is deprecated. Use QuickEval.for_rag() instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        from agent_evaluator.core.trackers.monitor import PerformanceMonitor as _PM
        monitor = _PM.for_rag_evaluation(output_dir=output_dir)
        return cls(monitor, **kwargs)

    @classmethod
    def for_security(cls, output_dir: str = "results/", **kwargs) -> EvalDecorator:
        """보안 평가에 최적화된 ``EvalDecorator`` 팩토리 메서드 (Gap S).

        ``PerformanceMonitor.for_secure_agents()`` 로 monitor 를 생성한다.
        보안 지표(InputSanitization, OutputLeakage, ToolAuth 등)가 기본 활성화된다.

        Example::

            eval = EvalDecorator.for_security("results/")

            @eval(task_type="tool_use")
            def secure_agent(question, ground_truth=""): ...
        """
        import warnings as _warnings
        _warnings.warn(
            "EvalDecorator.for_security() is deprecated. Use QuickEval.for_security() instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        from agent_evaluator.core.trackers.monitor import PerformanceMonitor as _PM
        monitor = _PM.for_secure_agents(output_dir=output_dir)
        return cls(monitor, **kwargs)

    def update_defaults(self, **kwargs) -> EvalDecorator:
        """기본값을 부분 업데이트한다. 변경사항은 이후 생성되는 데코레이터에 적용된다.
        체이닝을 지원한다: ``eval.update_defaults(model_name="gpt-4-turbo").update_defaults(timeout=30)``.

        Returns:
            self (체이닝 지원)
        """
        self._defaults.update(kwargs)
        return self

    def __repr__(self) -> str:
        framework = self._defaults.get("framework", "native")
        model_name = self._defaults.get("model_name", "")
        tcr_tracker = getattr(self._monitor, "tcr_tracker", None)
        tasks = len(tcr_tracker.tasks) if tcr_tracker is not None else 0
        return (
            f"EvalDecorator(framework={framework!r}, model_name={model_name!r}, tasks={tasks})"
        )

    # E1/D1: task_type 단축 속성 — QuickEval과 동일한 편의 문법 지원
    # @eval.qa 또는 @eval.qa(score_fn=...) 모두 지원 (_ShortcutCallable 사용)
    @property
    def qa(self) -> _ShortcutCallable:
        """``@eval.qa`` 또는 ``@eval.qa(score_fn=...)`` 단축키 (D1)."""
        return _ShortcutCallable(self, "qa")

    @property
    def tool_use(self) -> _ShortcutCallable:
        """``@eval.tool_use`` 또는 ``@eval.tool_use(timeout=5.0)`` 단축키 (D1)."""
        return _ShortcutCallable(self, "tool_use")

    @property
    def rag(self) -> _ShortcutCallable:
        """``@eval.rag`` 또는 ``@eval.rag(score_fn=...)`` 단축키 (D1/H4).

        ``rag_mode=True`` + ``context_arg="context"`` 자동 설정.
        """
        return _ShortcutCallable(
            self, "information_retrieval",
            context_arg=self._defaults.get("context_arg") or "context",
            rag_mode=True,
            enable_hallucination=True,
        )

    @property
    def code(self) -> _ShortcutCallable:
        """``@eval.code`` 또는 ``@eval.code(score_fn=...)`` 단축키 (D1)."""
        return _ShortcutCallable(self, "code_generation")

    @property
    def reasoning(self) -> _ShortcutCallable:
        """``@eval.reasoning`` 단축키 (D1)."""
        return _ShortcutCallable(self, "reasoning")

    @property
    def planning(self) -> _ShortcutCallable:
        """``@eval.planning`` 단축키 (D1)."""
        return _ShortcutCallable(self, "planning")

    @property
    def data_analysis(self) -> _ShortcutCallable:
        """``@eval.data_analysis`` 단축키 (D1)."""
        return _ShortcutCallable(self, "data_analysis")

    @property
    def creative(self) -> _ShortcutCallable:
        """``@eval.creative`` 단축키 (D1)."""
        return _ShortcutCallable(self, "creative")

    @property
    def multi_agent(self) -> _ShortcutCallable:
        """``@eval.multi_agent`` 단축키 (D1)."""
        return _ShortcutCallable(self, "tool_use")

    @property
    def secure(self) -> _ShortcutCallable:
        """``@eval.secure`` 단축키 (D1/H4) — ``security=SecurityConfig()`` 자동 설정."""
        return _ShortcutCallable(self, "tool_use", security=SecurityConfig())

    @property
    def streaming(self) -> _ShortcutCallable:
        """``@eval.streaming`` 또는 ``@eval.streaming(score_fn=...)`` 단축키 (D1/D4).

        generator/async generator 함수 평가용. task_type은 agent_eval이 자동 처리.
        """
        return _ShortcutCallable(self, "qa")

    @classmethod
    def for_llm_judge(cls, output_dir: str = "results/", model: str = "gpt-5-nano", **kwargs) -> EvalDecorator:
        """LLM Judge 평가에 최적화된 ``EvalDecorator`` 팩토리 메서드.

        ``LLMJudge`` 와 ``enable_llm_judge=True`` 를 자동 설정한다.
        ``openai``/``anthropic``는 코어 의존성이라 추가 설치 불필요 — API 키만 있으면 된다.

        Example::

            eval = EvalDecorator.for_llm_judge("results/", model="gpt-5-nano")

            @eval(task_type="qa")
            def agent(question, ground_truth=""): ...
        """
        import warnings as _warnings
        _warnings.warn(
            "EvalDecorator.for_llm_judge() is deprecated. Use QuickEval.for_llm_judge() instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        from agent_evaluator.core.trackers.monitor import PerformanceMonitor as _PM
        try:
            # verify llm_judge import is available before creating monitor
            from agent_evaluator.integrations.llm_judge import LLMJudge  # noqa: F401
            monitor = _PM(output_dir=output_dir, enable_llm_judge=True, judge_model=model)
        except ImportError:
            # llm extras 미설치 시 judge 없이 생성 (graceful degradation)
            logger.debug("LLMJudge creation failed (needs the llm extras) — falling back to enable_llm_judge=False")
            monitor = _PM(output_dir=output_dir)
        return cls(monitor, **kwargs)


# ---------------------------------------------------------------------------
# agent_eval_async — agent_eval 의 alias (sync/async 자동 감지하므로 동일)
# ---------------------------------------------------------------------------

agent_eval_async = agent_eval
"""agent_eval 의 별칭. async 함수에 사용하지만 agent_eval 이 이미 자동 감지하므로 동일하다."""

agent_eval_with_retry = agent_eval
"""agent_eval 의 별칭. max_retries/retry_on/delay/backoff 등 재시도 파라미터를 강조하기 위한 alias."""

