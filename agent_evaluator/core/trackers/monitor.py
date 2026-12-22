"""
agent_evaluator.core.trackers.monitor
========================================
PerformanceMonitor — central orchestrator that ties all tracker layers together.
Also contains create_demo_data() and run_demo() helper functions.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import os
import re
import statistics
import tempfile
import threading
import urllib.error
import urllib.request
import uuid
import warnings
from collections import defaultdict, deque
from dataclasses import asdict
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, Literal, cast

from ...exceptions import MetricComputationError, StorageError, ValidationError

# SPEC-000 Commit 0: 전 Gate 공유 인프라(gates/base.py)에서 가져옴 — 동작 변경 없음
from ...gates.base import assemble_overall
from ...gates.gate_a_goal import aggregate as gate_a_aggregate
from ...gates.gate_b_behavioral import aggregate as gate_b_aggregate
from ...gates.gate_c_reliability import aggregate as gate_c_aggregate
from ...gates.gate_d_performance import aggregate as gate_d_aggregate
from ...gates.gate_e_security import aggregate as gate_e_aggregate

# SPEC-000 Commit 1: Gate F 집계 로직 이관
from ...gates.gate_f_multiagent import aggregate as gate_f_aggregate
from ...gates.gate_g_observability import aggregate as gate_g_aggregate
from ...utils.lazy_import import LazyModule as _LazyModule
from .base import BaseTracker, EvaluationReport, TaskResult, TaskType, _TaskContext
from .conversation import ConversationSession
from .layer1 import (
    _TCR_PARTIAL_THRESHOLD,
    AccuracyEvaluator,
    HallucinationDetector,
    LatencyTracker,
    MultimodalMetricsTracker,
    ResponseQualityEvaluator,
    TaskCompletionTracker,
    TokenEconomyTracker,
)
from .layer2 import (
    AgentCoordinationTracker,
    RetryCorrectionTracker,
    ToolCallAnalyzer,
    ToolSelectionTracker,
    WorkflowExecutionTracker,
)
from .security import (
    InputSanitizationTracker,
    OutputLeakageDetector,
    PrivilegeEscalationDetector,
    ToolAuthorizationTracker,
    ToolChainAttackDetector,
)

try:
    from .feedback import ImplicitFeedbackTracker as _ImplicitFeedbackTracker
    _FEEDBACK_AVAILABLE = True
except ImportError:
    _ImplicitFeedbackTracker = None  # type: ignore[assignment,misc]
    _FEEDBACK_AVAILABLE = False

# SPEC-041: 런타임엔 지연 로딩 프록시(훅 콜드스타트 eager import 제거), 타입 체커엔
# 실제 모듈로 보이게 해 `-> pd.DataFrame` 어노테이션이 해석되게 한다(layer1.py 참고).
if TYPE_CHECKING:
    import numpy as np
    import pandas as pd
else:
    np = _LazyModule("numpy")
    pd = _LazyModule("pandas")

logger = logging.getLogger(__name__)


def _json_sanitize(obj: Any) -> Any:
    """Recursively replace NaN / ±Infinity floats with ``None`` so the written
    file is valid *strict* JSON.

    ``json.dump(..., default=_json_serializer)`` cannot do this: ``default`` is
    only consulted for types the encoder does not recognise, and ``float`` is
    recognised — a NaN is emitted as the bare token ``NaN``, which ``json.load``
    accepts but ``JSON.parse`` (the dashboard) and every strict parser reject.
    A NaN normally can't reach here (the SDK guards every ratio), but an
    externally supplied ``score_fn`` / a hand-built result dict can carry one.
    """
    if isinstance(obj, float):
        return None if (math.isnan(obj) or math.isinf(obj)) else obj
    if isinstance(obj, dict):
        return {k: _json_sanitize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_sanitize(v) for v in obj]
    return obj


def _json_serializer(obj: Any) -> Any:
    """Custom JSON serializer for non-standard types used by save_to_file()."""
    if isinstance(obj, float) and (math.isnan(obj) or math.isinf(obj)):
        return None  # NaN / ±Infinity → null (see _json_sanitize; belt-and-braces)
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, bytes):
        return obj.decode("utf-8", errors="replace")
    logger.debug("JSON serialization fallback for type %s", type(obj).__name__)
    return str(obj)


# R: 스트리밍 직렬화 임계값 — 태스크 수가 이 값 이상이면 메모리 효율적 스트리밍 모드 사용
_STREAMING_THRESHOLD: int = 5000


def _write_json_streaming(file_obj: Any, data: dict[str, Any], tasks_list: list) -> None:
    """대용량 tasks를 chunk 단위로 파일에 직접 기록합니다 (R 항목).

    전체 data dict를 메모리에 한 번에 직렬화하지 않고, tasks 제외한 필드를 먼저
    쓴 뒤 tasks를 하나씩 직렬화해 기록합니다. 결과 파일은 유효한 JSON입니다.

    Args:
        file_obj: 쓰기용 파일 객체 (open(..., 'w') 또는 os.fdopen(..., 'w')).
        data: save_to_file() 에서 구성한 전체 데이터 딕셔너리 (tasks 포함).
        tasks_list: 직렬화된 태스크 딕셔너리 리스트 (data["tasks"] 와 동일).
    """
    import json as _json

    # tasks 제외한 나머지 필드를 딕셔너리로 구성 후 직렬화. _json_sanitize로
    # NaN/Infinity를 null로 바꿔 strict JSON을 보장한다(스트리밍 경로는 header와
    # task를 개별 직렬화하므로 각각에 적용 — 전체 복사본을 만들지 않는다).
    header = {k: _json_sanitize(v) for k, v in data.items() if k != "tasks"}
    # indent 없이 직렬화 — 스트리밍 모드에서는 indent 비용 생략
    header_str = _json.dumps(
        header, ensure_ascii=False, allow_nan=False, default=_json_serializer
    )
    # 닫는 "}" 제거 후 "tasks" 키를 이어 붙임
    file_obj.write(header_str[:-1])  # "}" 제거
    file_obj.write(', "tasks": [')

    for i, task in enumerate(tasks_list):
        if i > 0:
            file_obj.write(",")
        file_obj.write(
            _json.dumps(
                _json_sanitize(task), ensure_ascii=False,
                allow_nan=False, default=_json_serializer,
            )
        )

    file_obj.write("]}")


# ResponseQualityEvaluator의 total_score는 0-5 척도.
# compare_with_thresholds()에서 사용자 친화적인 0-10 척도로 변환할 때 이 인수를 곱한다.
_QUALITY_SCORE_TO_10_SCALE: float = 2.0

# Pre-compiled regex and stopword set used inside record_task() hot path.
# Defined at module level to avoid re-creating identical objects on every call.
_RE_NON_WORD = re.compile(r'[^\w\s]')
_QUALITY_EVAL_STOPWORDS: frozenset = frozenset({
    "이", "가", "은", "는", "을", "를", "의", "에", "도", "로",
    "the", "a", "an", "is", "are", "was", "were", "in", "on", "at",
    # 길이 2 이상이지만 내용어가 아닌 영어 기능어 — completeness 허위 상향 방지
    "of", "or", "if", "by", "to", "as", "so", "it", "do", "no",
    "be", "up", "my", "he", "we", "its", "for", "and", "but", "not",
    "you", "she", "they", "this", "that", "with", "from", "have",
})

# TaskType → OpenInference span kind 매핑 (모듈 상수 — 매 호출마다 재생성 방지)
# 의미론적으로 올바른 kind 사용:
#   LLM       — 직접적인 LLM 출력 평가 (qa, 코드생성, 창작, 문서, 추론)
#   RETRIEVER — RAG/검색 파이프라인 (information_retrieval)
#   TOOL      — 에이전트 도구 호출 (tool_use)
#   AGENT     — 에이전트 계획/오케스트레이션 (planning)
#   CHAIN     — 멀티스텝 파이프라인 (data_analysis)
# 참고: Phoenix "Top models by cost/tokens" 차트는 LLM kind 스팬만 집계하므로
#       RETRIEVER/TOOL/AGENT/CHAIN 태스크는 Traces 탭에서 직접 확인.
_OTEL_SPAN_KIND_MAP: dict[str, str] = {
    "qa": "LLM",
    "code_generation": "LLM",
    "coding": "LLM",
    "creative": "LLM",
    "document_creation": "LLM",
    "reasoning": "LLM",
    "information_retrieval": "RETRIEVER",
    "tool_use": "TOOL",
    "planning": "AGENT",
    "data_analysis": "CHAIN",
}

# 신규 Claude/OpenAI 모델명 → Phoenix(LiteLLM) 가격 테이블 등록명 매핑
# Phoenix는 LiteLLM 가격 DB를 사용하므로 미등록 모델은 "Top models by cost"에 표시 안 됨.
# 신규 모델은 nearest 등록 모델로 매핑해 비용 추정이 가능하게 한다.
_PHOENIX_MODEL_ALIAS: dict[str, str] = {
    # Claude 4.x / 4.5 / 4.6 → 가장 가까운 등록 모델
    "claude-opus-4-6":              "claude-3-opus-20240229",
    "claude-sonnet-4-6":            "claude-3-5-sonnet-20241022",
    "claude-haiku-4-5":             "claude-3-5-haiku-20241022",
    "claude-haiku-4-5-20251001":    "claude-3-5-haiku-20241022",
    # GPT-4o 계열
    "gpt-4o-mini-2024-07-18":       "gpt-4o-mini",
    "gpt-4o-2024-11-20":            "gpt-4o",
    "gpt-4o-2024-08-06":            "gpt-4o",
}

# OTEL 속성 크기 제한 — Phoenix OTLP HTTP 기본 4MB이나 속성값 개별 권장치
_OTEL_ATTR_MAX_LEN: int = 4096

# Phoenix Annotation API 재시도 백오프 (초).
# Phoenix는 수신한 스팬을 비동기로 DB에 인덱싱하므로, force_flush() 직후의 annotation
# POST는 대상 스팬/트레이스/세션이 아직 없어 HTTP 404를 반환할 수 있다. 아래 스케줄대로
# 지수 백오프하며 재시도한다 (누적 대기 최대 ~7.5초). 연결 오류(Phoenix 미실행)는
# 2회 실패 후 즉시 포기한다. 환경변수 AGENT_EVAL_PHOENIX_ANNOTATION_RETRY_DELAYS 로
# 쉼표 구분 실수 목록을 지정해 덮어쓸 수 있다 (예: "1,2,4,8,16").
def _load_phoenix_annotation_retry_delays() -> tuple[float, ...]:
    raw = os.getenv("AGENT_EVAL_PHOENIX_ANNOTATION_RETRY_DELAYS", "")
    if raw.strip():
        try:
            parsed = tuple(
                float(p) for p in raw.split(",") if p.strip()
            )
            if parsed:
                return parsed
        except ValueError:
            logger.warning(
                "AGENT_EVAL_PHOENIX_ANNOTATION_RETRY_DELAYS is malformed (%r); using defaults", raw
            )
    return (0.5, 1.0, 2.0, 4.0)


_PHOENIX_ANNOTATION_RETRY_DELAYS: tuple[float, ...] = _load_phoenix_annotation_retry_delays()


# OTLP 트레이스/메트릭 전송은 표준 규격이라 어떤 백엔드(Jaeger·Tempo·Grafana·Datadog·
# OTel Collector 등)로도 코드 변경 없이 나간다. 그러나 evaluation 점수를 스팬/트레이스/
# 세션에 첨부하는 것은 Phoenix 전용 REST(`/v1/*_annotations`)라, 엔드포인트가 Phoenix가
# 아닐 때 이 POST를 굳이 재시도하면 save_to_file()이 불필요하게 지연된다. base URL당 1회
# `/arize_phoenix_version` 을 확인해 결과를 캐시한다.
_PHOENIX_PROBE_CACHE: dict[str, str] = {}


def _probe_phoenix_endpoint(base: str) -> str:
    """base URL이 Arize Phoenix인지 1회 판별하고 캐시한다.

    Returns:
        ``"phoenix"``     — 확인됨 (annotation REST를 정상 재시도)
        ``"unknown"``     — 응답은 있으나 미확인 (미래 버전 가능성 → 재시도 없이 1회만 시도)
        ``"unreachable"`` — 연결 불가 (annotation POST를 건너뜀; OTLP 트레이스는 별개)
    """
    cached = _PHOENIX_PROBE_CACHE.get(base)
    if cached is not None:
        return cached
    verdict = "unknown"
    try:
        req = urllib.request.Request(f"{base}/arize_phoenix_version", method="GET")
        with urllib.request.urlopen(req, timeout=2) as resp:
            # 이 라우트가 2xx면 Phoenix다 (다른 서비스에는 존재하지 않는 경로).
            verdict = "phoenix" if 200 <= resp.status < 300 else "unknown"
    except urllib.error.HTTPError:
        # 무언가 응답함 — 미래 Phoenix가 라우트를 옮겼거나 프록시가 앞에 있을 수 있음
        verdict = "unknown"
    except Exception:
        verdict = "unreachable"
    _PHOENIX_PROBE_CACHE[base] = verdict
    return verdict


class _RunningTCRView:
    """SPEC-004 REQ-2: ``retention_mode="windowed"`` 에서 Gate A/C의 TCR 컴포넌트가
    윈도우 밖으로 밀려난 태스크의 기여분까지 반영하도록, ``record_task()`` 시점에
    갱신되는 러닝 집계(``PerformanceMonitor._running_tcr_agg``)를
    ``TaskCompletionTracker.calculate_tcr()`` 와 동일한 반환 형태로 노출하는 얇은 뷰.

    실제 ``TaskCompletionTracker`` 인스턴스를 대체하지 않으며, ``_compute_harness_groups``
    내부에서 Gate A/C의 ``aggregate.compute()`` 호출 시에만 주입된다. 이 뷰는 전체 이력
    기준 TCR(가중 완료율/성공-부분-실패 카운트)만 제공한다 — ``task_type`` 별 분해는
    지원하지 않는다(REQ-2 축소 범위, SPEC-004 구현 노트 참조).
    """

    def __init__(self, agg: dict[str, float]) -> None:
        self._agg = agg

    def calculate_tcr(self, task_type: str | None = None) -> dict[str, float]:
        """전체 이력 기준 러닝 집계로부터 TCR 통계를 계산한다.

        Args:
            task_type: 받아들이기만 하고 무시한다 — 러닝 집계는 task_type별로
                분해되지 않는다(REQ-2 축소 범위).
        """
        total = int(self._agg["total_count"])
        if total == 0:
            return {"tcr": 0.0, "total_tasks": 0}
        tcr = (self._agg["weighted_sum"] / total) * 100
        full = int(self._agg["full_success"])
        return {
            "tcr": round(tcr, 2),
            "total_tasks": total,
            "full_success": full,
            "partial_success": int(self._agg["partial_success"]),
            "failures": int(self._agg["failures"]),
            "success_rate": round((full / total) * 100, 2),
        }


class PerformanceMonitor:
    """Main performance monitoring and reporting system"""

    def __init__(
        self,
        pricing: dict[str, float] | None = None,
        model_name: str = "",
        session_label: str = "",
        enable_transparency: bool = False,
        enable_hallucination_detection: bool = False,
        enable_security_metrics: bool = False,
        security_config: dict[str, Any] | None = None,
        output_dir: str | Path | None = None,
        # LLM Judge (Phase 1-A)
        enable_llm_judge: bool = False,
        judge_model: str | None = None,
        judge_sample_rate: float = 0.1,
        judge_budget_per_day: float | None = None,
        judge_budget_storage_path: str | None = None,
        # G-Eval 스타일 커스텀 평가 기준 (DeepEval 대체)
        # 예: ["medical_accuracy", "citation_quality"]
        judge_criteria: list[str] | None = None,
        # LLM Judge context 잘림 한도 (기본 4000자 — RAG 문서 1~2페이지 커버)
        judge_max_context_chars: int = 4000,
        # LLM Judge escalation — primary 점수 미달 시 상위 모델 자동 재채점 (v0.8.3+)
        judge_escalation_model: str | None = None,
        judge_escalation_threshold: float = 2.5,
        # v1.4.0: score with this model when the output's own model is the judge model
        judge_independent_model: str | None = None,
        # v1.5.0: "risk" — judge risky outputs always and the rest at judge_sample_rate
        judge_select: str | None = None,
        # LLM Judge 샘플링 재현성 시드
        judge_seed: int | None = None,
        # 한국어 형태소 분석 기반 토큰화 (kiwipiepy 필요)
        use_korean_tokenizer: bool = False,
        # 의미 기반 환각 탐지 (sentence-transformers 필요, opt-in)
        use_semantic_hallucination: bool = False,
        semantic_weight: float = 0.5,
        # Anomaly Detection (Phase 3-B)
        enable_anomaly_detection: bool = False,
        anomaly_baseline_window: int = 100,
        anomaly_detection_window: int = 20,
        # Task 2: auto_save — record_task() 마다 주기적으로 save_to_file() 자동 호출
        auto_save: bool = False,
        auto_save_interval: int = 10,
        auto_save_filename: str = "auto_save",
        # D3: 선택적 보안 트래커 활성화 (enable_security_metrics=True 일 때만 유효)
        enabled_security_trackers: list[str] | None = None,
        # D2: OTEL 자식 스팬 — chain_steps 각 항목을 별도 자식 스팬으로 발행
        enable_otel_child_spans: bool = False,
        # Phase 1: Harness D Config 파라미터 연동
        ttft_variability_config: Any | None = None,
        cost_predictability_config: Any | None = None,
        # Gate A TCR 가중치 (0.0~1.0, 기본 0.4) — TCR과 Config 지표의 상대 중요도 조정
        gate_a_tcr_weight: float = 0.4,
        # Gate C TCR 가중치 (0.0~1.0, 기본 0.4) — TCR과 Reliability Config 지표의 상대 중요도 조정
        gate_c_tcr_weight: float = 0.4,
        # Gate B 루프 감지 가중치 (0.0~1.0, 기본 0.0 = 단순 평균) — 루프 감지와 나머지 5개 지표의 상대 중요도 조정
        gate_b_loop_weight: float = 0.0,
        # SPEC-002: 전 Gate 공통 최소 표본 가드 기본값 (Config 자체 min_samples가 없는 지표용)
        min_samples_default: int = 3,
        # SPEC-007: 감사/재현성 lineage — 사용자 지정 태그 (선택)
        prompt_version: str | None = None,
        agent_version: str | None = None,
        # SPEC-029: agent_version="auto"(SPEC-027)가 만드는 dirty-hash 태그에 사람이
        # 읽을 수 있는 한 줄 메모를 붙인다 — 순수 표시용, 점수 계산에는 관여하지 않는다.
        iteration_note: str | None = None,
        # SPEC-041 P18: 이 run에서 실제로 쓴 시스템 프롬프트 본문 / 에이전트 설정 스냅샷
        # (선택). 지정하면 lineage에 본문 + sha1 해시로 실려, build_insights()가 두 run을
        # 대조해 "무엇이 바뀌어 어느 Gate가 움직였나"(insights.change_attribution)를 낸다.
        # 순수 메타데이터 — 점수 계산에는 관여하지 않는다.
        prompt_text: str | None = None,
        # SPEC-041 P61: repo-relative path of the file the system prompt lives in
        # (optional). Lets `agent-eval improve patch` emit a real unified diff of
        # that file for a prompt_edit proposal. Pure metadata.
        prompt_source_path: str | None = None,
        config_snapshot: dict[str, Any] | None = None,
        # SPEC-041 P28: 완전 재현 매니페스트용 (선택). model_params는 디코딩 파라미터
        # (temperature/top_p/seed 등), dataset_ref는 평가셋 식별자/해시. 지정하면
        # lineage.reproducibility_manifest에 실린다 — 순수 메타데이터.
        model_params: dict[str, Any] | None = None,
        dataset_ref: str | None = None,
        # SPEC-004: 옵트인 스트리밍 리텐션 모드 — 기본값 "full"은 기존 동작과 100% 동일.
        retention_mode: Literal["full", "windowed"] = "full",
        window_size: int = 10000,
        # SPEC-016: 옵트인 영속성 저장소 백엔드 — 기본값 "json"은 기존 save_to_file() 동작과
        # 100% 동일. "sqlite"는 task_id 기준 upsert 증분 쓰기 + 다중 writer 동시쓰기 지원.
        storage_backend: Literal["json", "sqlite"] = "json",
        # SPEC-020: 옵트인 저장 계층 PII redaction — 기본값 False는 기존 save_to_file() 동작과
        # 100% 동일. True면 저장 시점에만(인메모리 self.tasks는 원문 유지) question/response/
        # ground_truth/context에서 Gate E의 기존 _PII_PATTERNS를 재사용해 마스킹한다.
        enable_pii_redaction: bool = False,
        pii_redaction_categories: list[str] | None = None,
        # v1.2: how Gate A counts TCR — "verified" (default: only tasks whose outcome was
        # checked) or "legacy" (v1.1.x: every task that returned without error).
        gate_a_tcr_mode: str = "verified",
        # v1.2: Gates that do not apply to this monitor's runs — {gate_id: reason}. They get
        # measurement.state "not_applicable" (no score, not counted in overall / coverage).
        not_applicable_gates: dict[str, str] | None = None,
        # v1.2: LLM-judge transport — a local / self-hosted model or the host's own gateway.
        # judge_provider: "anthropic" | "openai" | "ollama" | "openai_compatible" | "custom".
        # judge_call_fn(system_prompt, user_message, model) -> text routes every judge call
        # through the host (its model queue, quotas, logging).
        judge_provider: str | None = None,
        judge_base_url: str | None = None,
        judge_call_fn: Callable[[str, str, str], Any] | None = None,
        judge_request_timeout: float | None = None,
        judge_think: bool | None = False,
        # v1.2: evaluation profile — "qa" / "document" / "code" / "structured" / "message" /
        # "review" / "rag" / "tool_use" / "multi_agent" / "legacy", an EvalProfile, or "auto"
        # (picked from the recorded tasks at report time). See agent_evaluator.profiles.
        # Explicit arguments (not_applicable_gates, gate_a_tcr_mode, judge_criteria) win.
        profile: Any = None,
        # v1.2.2: host hooks run at the start of record_task —
        # fn(task_result, options) -> task_result.
        # `options` holds the record_task keyword options (ground_truth, context, expected_elements)
        # and may be edited. Use agent_evaluator.task_transforms to adjust the frozen TaskResult.
        pre_record: list[Callable[[Any, dict[str, Any]], Any]] | None = None,
        # v1.2.2: whether Gate C (Reliability) also counts SLA breaches. Gate D already scores
        # latency; a host that shows both Gates can set False so one slow answer is not reported
        # twice (C then measures completion and the reliability components only).
        gate_c_include_sla: bool = True,
        # v1.3.0: check every output before it is scored
        # (agent_evaluator.task_transforms.check_output) —
        # an undelivered result (empty, loop, work notes, cut-off markup, off-topic, figures that
        # contradict the evidence) is a verified failure, HTML is scored on its visible text, the
        # request's content keywords are the expected elements, and shape instructions ("10장으로")
        # are checked. Findings: task.extra["output_signals"]. Runs after the pre_record hooks.
        output_checks: bool = False,
        # v1.3.2: with profile="auto", use another profile for a detected kind — e.g.
        # {"message": "qa"} when short answers must still explain their reasoning (Gate G).
        profile_aliases: dict[str, str] | None = None,
    ):
        """
        Initialize Performance Monitor

        Args:
            pricing: Token pricing (default: Claude Sonnet 4.5 pricing)
            model_name: Model name used for this evaluation (e.g. "claude-sonnet-4-5").
                Stored in the result JSON so the dashboard can highlight the correct
                pricing row and display it in the cost banner.
            enable_transparency: Enable transparency logging (traces, annotations)
            enable_hallucination_detection: Enable Layer1 hallucination detection (opt-in)
                - False (default): Disable hallucination detection for maximum performance
                - True: Automatic rule-based hallucination detection (no external deps)
            enable_security_metrics: Enable security metrics tracking (opt-in)
                - False (default): No security tracking, best performance
                - True: Track input/output security and authorization compliance
            security_config: Security configuration (allowed_tools, restricted_tools)
            output_dir: Output directory for results
            enable_llm_judge: Enable LLM-as-Judge automatic scoring (opt-in).
                When True, each recorded task with a question+response is evaluated
                by the judge model on 3 dimensions (completeness, relevance,
                factual_consistency). Requires ANTHROPIC_API_KEY or OPENAI_API_KEY.
            judge_model: Model used for judging.  ``None`` (default) → ``agent-eval init``
                으로 설정한 API 키·모델명(OPENAI_MODEL / ANTHROPIC_MODEL)에서 자동 결정.
                OPENAI_API_KEY가 있으면 openai_model, ANTHROPIC_API_KEY가 있으면
                anthropic_model 사용. Supports any Claude or OpenAI chat model.
            judge_select: v1.5.0 — ``"risk"``: judge every output the rule checks flagged (or the
                host marked with ``with_judge_priority``) and the rest at ``judge_sample_rate``.
            judge_independent_model: v1.4.0 — when a task's output was written by the judge
                model itself (``extra["output_model"]`` or ``model_name``), this model scores it
                instead; ``judge_call_fn`` receives this model name. None keeps the judge model.
            judge_sample_rate: Fraction of tasks to judge (0.0–1.0).  Use < 1.0 to
                control API costs in high-volume evaluations.
            judge_budget_per_day: Optional USD hard cap per calendar day.  When
                cumulative judge cost exceeds this value, further judge calls are
                skipped with a RuntimeWarning.
            judge_budget_storage_path: JSON 파일 경로. 지정 시 일일 예산 누적액을 파일에
                영속 저장하여 프로세스 재시작 후에도 당일 예산이 유지된다.
                예: ``".judge_budget.json"``. None(기본값)이면 in-memory only.
            use_korean_tokenizer: True 이면 AccuracyEvaluator / HallucinationDetector 에서
                kiwipiepy 형태소 분석기를 사용한다 (pip install "agent-evaluator[korean]" 필요).
                미설치 시 공백 분리 폴백으로 동작하며 경고 로그가 출력된다.
            use_semantic_hallucination: True 이면 HallucinationDetector 에서 sentence-transformers
                기반 의미 유사도를 활성화한다 (pip install "agent-evaluator[semantic]" 필요).
                미설치 시 단어 중복 방식으로 폴백한다.
            semantic_weight: 의미 유사도 혼합 비율 (0.0 = 단어 중복만, 1.0 = 의미 유사도만, 기본 0.5).
            enable_anomaly_detection: Enable automatic anomaly detection at save_to_file() time.
                When True, AnomalyDetector.scan() is called and results are stored under
                ``anomaly_data`` in the JSON output, making the dashboard 이상 감지 tab
                show real data. Requires no external dependencies.
            anomaly_baseline_window: Number of tasks used as the baseline for anomaly detection.
            anomaly_detection_window: Number of recent tasks used for current-state comparison.
            enabled_security_trackers: ``enable_security_metrics=True`` 일 때 활성화할 보안 트래커
                이름 목록. ``None`` 이면 전체 트래커 활성화(기존 동작).
                허용값: ``"InputSanitization"``, ``"OutputLeakage"``, ``"ToolAuthorization"``,
                ``"PrivilegeEscalation"``, ``"ToolChainAttack"``.
                ``enable_security_metrics=False`` 이면 이 파라미터는 무시된다.
            retention_mode: SPEC-004. ``"full"``(기본값)은 기존 동작과 100% 동일 —
                ``self.tasks`` 가 무제한으로 증식한다. ``"windowed"`` 는 옵트인 경로로,
                내부적으로 ``self.tasks`` (``tcr_tracker.tasks``)가 ``deque(maxlen=window_size)``
                처럼 동작해 오래된 태스크가 밀려난다. Gate A/C의 TCR 컴포넌트는
                ``record_task()`` 시점에 갱신되는 러닝 집계로 전체 이력을 계속 반영하지만,
                그 외 Gate 지표(개별 태스크의 ``extra`` 딕셔너리에 의존하는 항목)는
                windowed 상태의 태스크 목록만으로 재계산된다 — REQ-2 축소 구현,
                자세한 내용은 ``Docs/specs/SPEC-004-streaming-retention-mode.md`` 참고.
            window_size: ``retention_mode="windowed"`` 일 때의 최대 보관 태스크 수.
                양의 정수여야 하며, 0 이하이면 ``ValueError``.
        """
        # SPEC-004 REQ-4: window_size는 항상 양의 정수여야 한다 (retention_mode와 무관하게 검증).
        if not isinstance(window_size, int) or isinstance(window_size, bool) or window_size <= 0:
            raise ValueError(
                f"window_size must be a positive integer, got {window_size!r}"
            )
        if retention_mode not in ("full", "windowed"):
            raise ValueError(
                f"retention_mode must be 'full' or 'windowed', got {retention_mode!r}"
            )
        self._retention_mode: str = retention_mode
        self._window_size: int = window_size
        # Phase 2(구조적 확장성) — register_gate()로 등록된 서드파티 Gate. A-G(내장 7개)는
        # 서로 데이터 의존성이 있어(A→B, C→D, C→G) 이 레지스트리로 통합하지 않는다 —
        # 여기 등록되는 건 그런 상호의존이 없는 "독립 Gate"만을 위한 것이다.
        self._custom_gates: dict[str, Callable[[list, int], dict]] = {}

        # SPEC-016 REQ-1: storage_backend 검증 — "json"(기본값)/"sqlite" 외 값은 즉시 오류.
        if storage_backend not in ("json", "sqlite"):
            raise ValueError(
                f"storage_backend must be 'json' or 'sqlite', got {storage_backend!r}"
            )
        self._storage_backend: str = storage_backend
        # SPEC-004 REQ-2(축소 범위): Gate A/C의 TCR 컴포넌트만 전체 이력 기준 러닝 집계로 유지.
        # record_task()에서 windowed 모드일 때만 갱신되며(REQ-1: full 모드는 기존 동작과
        # 100% 동일해야 하므로 불필요한 유지비용을 두지 않는다), _RunningTCRView를 통해
        # gate_a_aggregate.compute()/gate_c_aggregate.compute()에 주입된다.
        self._running_tcr_agg: dict[str, float] = {
            "weighted_sum": 0.0,
            "total_count": 0,
            "full_success": 0,
            "partial_success": 0,
            "failures": 0,
        }
        # SPEC-018 Phase 1-7: Gate E/F/G/B/A/C/D 러닝 집계 — "full" 모드에서는 인스턴스화조차 되지 않는다.
        if self._retention_mode == "windowed":
            from ...gates.shared_metrics import (
                GateASharedAgg,
                GateBSharedAgg,
                GateCRetryConsistencyAgg,
                GateCSharedAgg,
                GateDSharedAgg,
                GateESharedAgg,
                GateFSharedAgg,
                GateGSharedAgg,
            )
            self._running_gate_e_agg = GateESharedAgg()
            self._running_gate_f_agg = GateFSharedAgg()
            self._running_gate_g_agg = GateGSharedAgg()
            self._running_gate_b_agg = GateBSharedAgg()
            self._running_gate_a_agg = GateASharedAgg()
            self._running_gate_c_agg = GateCSharedAgg()
            self._running_gate_c_retry_agg = GateCRetryConsistencyAgg()
            self._running_gate_d_agg = GateDSharedAgg()

        if pricing is None:
            pricing = {"input": 0.003, "output": 0.015}  # Default: Claude Sonnet 4.5

        # model_name 미지정 시 .env 설정에서 자동 읽기
        # 규칙: 실제 API 키가 설정된 모델 우선. "your-..." 형태의 placeholder 키는 무시.
        if not model_name:
            try:
                from agent_evaluator.config import get_settings
                s = get_settings()
                _ak = s.anthropic_api_key or ""
                _ok = s.openai_api_key or ""
                # placeholder 키("your-"로 시작하는 템플릿 값) 무시
                _has_real_anthropic = bool(_ak) and not _ak.startswith("your-")
                _has_real_openai = bool(_ok) and not _ok.startswith("your-")
                if _has_real_anthropic:
                    model_name = s.anthropic_model or ""
                elif _has_real_openai:
                    model_name = s.openai_model or ""
                # 둘 다 없으면 model_name="" 유지 (ae/unspecified fallback)
            except Exception as _e:
                logger.debug("model_name setup failed (ignored): %s", _e)
        self.model_name = model_name

        # Configuration
        self.enable_hallucination_detection = enable_hallucination_detection
        self.enable_security_metrics = enable_security_metrics
        self.security_config = security_config or {}
        # SPEC-020: 옵트인 저장 계층 PII redaction (save_to_file()에서만 소비, 인메모리 태스크 무영향)
        self.enable_pii_redaction = enable_pii_redaction
        self.pii_redaction_categories = pii_redaction_categories

        # Zero Configuration: 자동 경로 감지
        from pathlib import Path
        if output_dir is None:
            from ...utils.path_helpers import get_evaluation_results_dir
            self.output_dir = get_evaluation_results_dir(create=False)
        else:
            self.output_dir = Path(output_dir)
        # ⚡ Lazy initialization: 디렉토리는 실제 저장 시점에 생성
        # self.output_dir.mkdir(parents=True, exist_ok=True)

        self._use_korean_tokenizer: bool = use_korean_tokenizer

        # Layer 1: Basic trackers (Native Metrics)
        self.tcr_tracker = TaskCompletionTracker()
        if self._retention_mode == "windowed":
            # SPEC-004 REQ-2: self.tasks(모니터 프로퍼티 → tcr_tracker.tasks)가
            # deque(maxlen=window_size)처럼 동작하도록 내부 저장소를 교체한다.
            # TaskCompletionTracker.add_task()/calculate_tcr()는 append/len/iterate만
            # 사용하므로 list ↔ deque 교체가 안전하다(REQ-1: "full" 모드는 영향 없음).
            self.tcr_tracker._tasks = deque(maxlen=self._window_size)  # type: ignore[assignment]
        self.accuracy_evaluator = AccuracyEvaluator(
            use_korean_tokenizer=use_korean_tokenizer
        )
        self.hallucination_detector = HallucinationDetector(
            use_korean_tokenizer=use_korean_tokenizer,
            use_semantic_similarity=use_semantic_hallucination,
            semantic_weight=semantic_weight,
        )
        self.quality_evaluator = ResponseQualityEvaluator()
        self.latency_tracker = LatencyTracker()
        self.token_tracker = TokenEconomyTracker(pricing)
        self.retry_tracker = RetryCorrectionTracker()

        # D3: enabled_security_trackers 정규화 — None이면 전체 트래커 활성화
        _ALL_SEC_TRACKERS = {
            "InputSanitization", "OutputLeakage", "ToolAuthorization",
            "PrivilegeEscalation", "ToolChainAttack",
        }
        _sec_set: set | None = (
            set(enabled_security_trackers) if enabled_security_trackers is not None else None
        )
        # D2: OTEL 자식 스팬 활성화 여부
        self.enable_otel_child_spans: bool = enable_otel_child_spans
        # Phase 1: Harness D Config 인스턴스 저장
        self._ttft_variability_config = ttft_variability_config
        self._cost_predictability_config = cost_predictability_config
        self._gate_a_tcr_weight = max(0.0, min(1.0, float(gate_a_tcr_weight)))
        from agent_evaluator.gates.gate_a_goal.aggregate import TCR_MODES as _TCR_MODES
        if gate_a_tcr_mode not in _TCR_MODES:
            raise ValueError(f"gate_a_tcr_mode must be one of {_TCR_MODES}, got {gate_a_tcr_mode!r}")
        # v1.2: evaluation profile (explicit arguments win over the profile's defaults)
        from agent_evaluator.profiles import resolve_profile as _resolve_profile
        self._profile_auto: bool = profile == "auto"
        self.profile = _resolve_profile(profile)
        if self.profile is not None:
            if self.profile.gate_a_tcr_mode and gate_a_tcr_mode == "verified":
                gate_a_tcr_mode = self.profile.gate_a_tcr_mode
            if judge_criteria is None and self.profile.judge_criteria:
                judge_criteria = list(self.profile.judge_criteria)
        self.gate_a_tcr_mode: str = gate_a_tcr_mode
        self._not_applicable_gates: dict[str, str] = {}
        # v1.3.2: stable reason codes next to the English reasons ("host", "profile:<name>")
        self._not_applicable_codes: dict[str, str] = {}
        self._profile_aliases: dict[str, str] = dict(profile_aliases or {})
        if self.profile is not None:
            for _gid, _why in self.profile.not_applicable_gates.items():
                self.set_gate_not_applicable(_gid, f"profile {self.profile.name}: {_why}",
                                             reason_code=f"profile:{self.profile.name}")
        for _gid, _why in (not_applicable_gates or {}).items():  # explicit — overrides the profile
            self.set_gate_not_applicable(_gid, _why)
        self._gate_c_tcr_weight = max(0.0, min(1.0, float(gate_c_tcr_weight)))
        self._gate_c_include_sla = bool(gate_c_include_sla)
        self._pre_record: list[Callable[[Any, dict[str, Any]], Any]] = list(pre_record or [])
        self._output_checks = bool(output_checks)
        self._gate_b_loop_weight = max(0.0, min(1.0, float(gate_b_loop_weight)))
        # SPEC-002: 전 Gate 공통 최소 표본 가드 기본값
        self._min_samples_default = max(1, int(min_samples_default))

        # SPEC-007: lineage 메타데이터 — sdk_version/git_commit은 인스턴스 생성 시 1회만 조회해 캐싱
        # (REQ-3: save_to_file 매 호출마다 서브프로세스를 띄우지 않는다)
        self._prompt_version = prompt_version
        self._agent_version = agent_version
        self._iteration_note = iteration_note
        self._prompt_text = prompt_text
        self._prompt_source_path = prompt_source_path
        self._config_snapshot = config_snapshot
        self._model_params = model_params
        self._dataset_ref = dataset_ref
        try:
            from importlib.metadata import version as _pkg_version_lookup
            self._sdk_version: str | None = _pkg_version_lookup("agent-evaluator")
        except Exception:
            self._sdk_version = None
        try:
            import subprocess as _subprocess
            _git_result = _subprocess.run(
                ["git", "rev-parse", "HEAD"],
                capture_output=True, text=True, timeout=2,
            )
            self._git_commit: str | None = (
                _git_result.stdout.strip() if _git_result.returncode == 0 else None
            )
        except Exception:
            # REQ-2: git 미설치·비-git 환경 등 어떤 실패든 예외 전파 없이 None
            self._git_commit = None

        # SPEC-027 REQ-1/2: agent_version="auto" sentinel — 위에서 이미 계산된
        # self._git_commit(1회 캐싱)을 그대로 재사용해 커밋 SHA 앞 8자를 기본 태그로
        # 삼는다. git 정보가 없으면(비-git 환경 등) 예외 없이 None으로 조용히 떨어뜨린다.
        if self._agent_version == "auto":
            if self._git_commit is None:
                self._agent_version = None
            else:
                _tag = self._git_commit[:8]
                # REQ-2: 커밋되지 않은 tracked 파일 변경(dirty 상태)이 있으면 그 diff를
                # 해시해 접미사로 붙인다 — 커밋 없이 코드를 고치고 바로 재실행하는
                # AOO ADE 로컬 개발 루프의 흔한 패턴에서, git commit SHA만으로는
                # 구분되지 않는 서로 다른 코드 상태를 구분하기 위함이다.
                try:
                    import hashlib as _hashlib
                    import subprocess as _subprocess
                    _diff_result = _subprocess.run(
                        ["git", "diff", "HEAD"],
                        capture_output=True, text=True, timeout=2,
                    )
                    _diff_text = _diff_result.stdout if _diff_result.returncode == 0 else ""
                    if _diff_text:
                        _diff_hash = _hashlib.sha256(_diff_text.encode("utf-8")).hexdigest()[:6]
                        _tag = f"{_tag}-dirty-{_diff_hash}"
                except Exception:
                    # git diff 실패(타임아웃·git 없음 등) — 커밋-only 태그로 안전 폴백
                    pass
                self._agent_version = _tag

        # Layer 1: Security trackers (optional)
        self.input_sanitizer = None
        self.output_leakage_detector = None
        self.tool_authorizer = None

        if enable_security_metrics:
            _sec_sample_rate: float = float(self.security_config.get('sample_rate', 1.0) or 1.0)
            if _sec_set is None or "InputSanitization" in _sec_set:
                self.input_sanitizer = InputSanitizationTracker(sample_rate=_sec_sample_rate)
            if _sec_set is None or "OutputLeakage" in _sec_set:
                self.output_leakage_detector = OutputLeakageDetector(sample_rate=_sec_sample_rate)
            if _sec_set is None or "ToolAuthorization" in _sec_set:
                self.tool_authorizer = ToolAuthorizationTracker(
                    allowed_tools=self.security_config.get('allowed_tools'),
                    restricted_tools=self.security_config.get('restricted_tools')
                )
            logger.info(
                "Security metrics (Layer 1) enabled (trackers=%s)",
                sorted(_sec_set) if _sec_set else "all",
            )

        # Layer 2: Agentic AI trackers
        self.tool_analyzer = ToolCallAnalyzer()  # Tool call efficiency
        self.tool_selection_tracker = ToolSelectionTracker()  # Tool selection accuracy
        self.agent_coordination_tracker = AgentCoordinationTracker()
        self.workflow_tracker = WorkflowExecutionTracker()

        # Layer 2: Agentic Security trackers (optional)
        self.privilege_escalation_detector = None
        self.tool_chain_attack_detector = None

        if enable_security_metrics:
            if _sec_set is None or "PrivilegeEscalation" in _sec_set:
                self.privilege_escalation_detector = PrivilegeEscalationDetector()
            if _sec_set is None or "ToolChainAttack" in _sec_set:
                self.tool_chain_attack_detector = ToolChainAttackDetector()
            logger.info(
                "Security metrics (Layer 2) enabled (trackers=%s)",
                sorted(_sec_set) if _sec_set else "all",
            )

        # RAG metrics tracker
        self._rag_metrics = {
            'faithfulness': [],
            'answer_relevancy': [],
            'context_recall': [],
            'context_precision': []
        }

        # load_from_file()이 저장된 파일에서 복원하는 선택적 상태(D4/Dashboard 호환).
        # 새로 생성된 모니터에서는 비어 있으며, generate_report()가 getattr()로 방어적으로 읽는다.
        self._advanced_metrics_summary: dict[str, Any] = {}
        self.evaluators: dict[str, Any] = {}

        # Test 투명성 추적 (선택적)
        self.enable_transparency = enable_transparency
        self.transparency_manager = None

        if enable_transparency:
            try:
                # CRITICAL FIX: Use correct relative import path
                from ...utils.transparency_manager import TestTransparencyManager
                self.transparency_manager = TestTransparencyManager(output_dir=str(self.output_dir))
                logger.info("Test transparency tracking enabled")
                # Auto audit: evaluation session started
                self.transparency_manager.log_event(
                    event_type="lifecycle",
                    user="system",
                    action="evaluation_started",
                    target_type="monitor",
                    target_id="performance_monitor",
                    details={
                        "enable_hallucination_detection": enable_hallucination_detection,
                        "enable_security_metrics": enable_security_metrics,
                        "output_dir": str(self.output_dir),
                    },
                    success=True,
                )
            except ImportError as e:
                logger.warning("transparency_manager not found: %s", e)
                logger.warning("Transparency tracking disabled")
                self.enable_transparency = False

        # LLM Judge (Phase 1-A, opt-in)
        self.enable_llm_judge = enable_llm_judge
        if judge_select not in (None, "risk"):
            raise ValueError('judge_select must be None or "risk"')
        self._judge_select = judge_select
        self.llm_judge = None
        if enable_llm_judge:
            try:
                from ...integrations.llm_judge import LLMJudge
                self.llm_judge = LLMJudge(
                    model=judge_model,
                    sample_rate=judge_sample_rate,
                    budget_per_day=judge_budget_per_day,
                    budget_storage_path=judge_budget_storage_path,
                    judge_criteria=judge_criteria,
                    max_context_chars=judge_max_context_chars,
                    escalation_model=judge_escalation_model,
                    escalation_threshold=judge_escalation_threshold,
                    seed=judge_seed,
                    provider=judge_provider,
                    base_url=judge_base_url,
                    call_fn=judge_call_fn,
                    request_timeout=judge_request_timeout,
                    think=judge_think,
                    independent_model=judge_independent_model,
                )
                logger.info("LLM Judge enabled (model=%s, sample_rate=%s)", self.llm_judge.model, judge_sample_rate)
            except ImportError as e:
                warnings.warn(f"LLM Judge initialization failed (missing dependency): {e}", RuntimeWarning, stacklevel=2)
                self.enable_llm_judge = False
            except Exception as e:
                logger.warning("LLM Judge unexpected initialization error: %s", e, exc_info=True)
                warnings.warn(f"LLM Judge initialization failed: {e}", RuntimeWarning, stacklevel=2)
                self.enable_llm_judge = False

        # SPEC-023: judge 모델과 실행 모델이 동일하면 자기평가(self-evaluation) 편향 위험 —
        # REQ-4: 이 판정을 한 번만 계산해 경고(아래)와 _build_lineage()의
        # judge_same_as_execution_model 필드가 동일한 값을 공유하게 한다.
        self._judge_same_as_execution_model = bool(
            self.model_name and self.llm_judge is not None
            and self.model_name == self.llm_judge.model
        )
        if self._judge_same_as_execution_model:
            assert self.llm_judge is not None  # _judge_same_as_execution_model 계산 조건에 이미 포함됨
            warnings.warn(
                f"PerformanceMonitor: judge_model({self.llm_judge.model!r}) is the same as the "
                "execution model_name. When a model scores its own output this is "
                "self-evaluation bias, not independent verification — especially "
                "pronounced with small local models. Specify a different model for "
                "judge_model if possible.",
                UserWarning,
                stacklevel=2,
            )

        # Phase 3-B: 이상 감지 (opt-in)
        self.enable_anomaly_detection = enable_anomaly_detection
        self._anomaly_baseline_window = anomaly_baseline_window
        self._anomaly_detection_window = anomaly_detection_window

        # 임계값 설정 (DataEditorManager에서 로드 가능)
        self._thresholds: dict[str, float] | None = None
        self.golden_dataset_path = None
        self._golden_datasets: list[Any] = []

        # Phase 1-C: 멀티턴 대화 세션 목록
        self.conversation_sessions: list[Any] = []

        # Phase 2-C: 암묵적 피드백 트래커 (optional — graceful degradation when unavailable)
        if _FEEDBACK_AVAILABLE and _ImplicitFeedbackTracker is not None:
            self.feedback_tracker: Any | None = _ImplicitFeedbackTracker()
        else:
            self.feedback_tracker = None

        # G3: 멀티모달 지표 트래커
        self.multimodal_tracker = MultimodalMetricsTracker()

        # Phase 2-A: StreamingEvaluator 스냅샷 (외부에서 set → save_to_file에 자동 포함)
        self._streaming_snapshot: dict[str, Any] | None = None

        # Thread safety: golden_datasets/conversation_sessions 동시 접근 보호
        # RLock allows the same thread to acquire the lock multiple times (re-entrant).
        # This prevents deadlocks when record_task() (already inside _lock) triggers
        # auto_save → save_to_file(), which also needs to read tasks safely.
        self._lock = threading.RLock()
        self._tasks_lock = self._lock  # alias — tasks 접근 보호용 (P 항목)

        # SPEC-014: generate_report() 캐시 — 직전 호출 이후 record_task()가 없었으면
        # _compute_harness_groups() 등 전체 재계산을 건너뛰고 캐시된 리포트를 재사용한다.
        # dirty-flag 읽기/쓰기는 self._lock으로 보호(REQ-5) — record_task()가 dirty=True로
        # 설정하고, invalidate_report_cache()가 post-record in-place 수정 지점(BUG-E6,
        # SPEC-006 비동기 judge 패치)에서 동일하게 호출된다.
        self._report_cache: EvaluationReport | None = None
        self._report_cache_dirty: bool = True

        # OTEL 세션 식별자 — Phoenix Sessions 탭 그룹핑용
        # session_label이 있으면 사람이 읽기 쉬운 형태로 구성 (예: "01_quality_eval_a3f2")
        _uid = str(uuid.uuid4())[:8]
        self._session_label: str = session_label
        self._otel_session_id: str = f"{session_label}_{_uid}" if session_label else _uid

        # Phoenix Annotation API 전송 대기열 — save_to_file() 시 일괄 POST
        self._pending_annotations: list[dict[str, Any]] = []

        # Phoenix Experiments — begin_experiment() / end_experiment() 로 관리
        self._phoenix_experiment_id: str | None = None
        self._phoenix_experiment_name: str | None = None
        self._phoenix_dataset_id: str | None = None

        # Task 2: auto_save — record_task() N회마다 save_to_file() 자동 호출
        self.auto_save: bool = auto_save
        self._auto_save_interval: int = max(1, auto_save_interval)
        self._auto_save_filename: str = auto_save_filename
        self._auto_save_counter: int = 0
        self._auto_save_lock = threading.Lock()

        # Q: get_live_stats() 성능 최적화 — 최근 태스크 캐시 (최대 5분)
        # record_task() 에서 (timestamp_float, TaskResult) 튜플로 추가
        from collections import deque as _deque
        # M8: maxlen=10000 prevents unbounded memory growth in long-running monitors.
        self._recent_tasks_cache: deque = _deque(maxlen=10000)
        self._cache_window_seconds: float = 300.0  # 최대 5분 보관

    @property
    def agent_version(self) -> str | None:
        """SPEC-027 REQ-3: 최종 해석된 ``agent_version`` 값.

        생성자에 리터럴 문자열을 넘겼으면 그 값을, ``"auto"``를 넘겼으면
        REQ-1/2가 계산한 실제 태그(예: ``"a1b2c3d4"``/``"a1b2c3d4-dirty-f3a91c"``)를,
        미지정(``None``)이면 ``None``을 반환한다. ``model_name``과 동일하게
        생성 시점에 결정되고 이후 불변인 필드라 setter는 없다.
        """
        return self._agent_version

    @property
    def golden_datasets(self) -> list[Any]:
        """Shallow copy of loaded golden datasets."""
        return list(self._golden_datasets)

    @golden_datasets.setter
    def golden_datasets(self, value: list[Any]) -> None:
        """Set golden datasets (used by load_golden_dataset)."""
        self._golden_datasets = list(value)

    @property
    def thresholds(self) -> dict[str, float] | None:
        """Evaluation threshold dict, or ``None`` if unset."""
        return self._thresholds

    @thresholds.setter
    def thresholds(self, value: dict[str, float] | None) -> None:
        """Set evaluation thresholds with type validation.

        Args:
            value: ``{"tcr": 85.0, "accuracy": 0.8, ...}`` or ``None``.

        Raises:
            ValidationError: If *value* is not a dict (or ``None``), or if any
                threshold value is non-numeric.
        """
        if value is None:
            self._thresholds = None
            return
        if not isinstance(value, dict):
            raise ValidationError(
                f"thresholds must be a dict or None, got {type(value).__name__!r}"
            )
        invalid = {k: v for k, v in value.items() if not isinstance(v, (int, float))}
        if invalid:
            raise ValidationError(
                f"threshold values must be numeric (int or float). "
                f"Invalid entries: {invalid}"
            )
        self._thresholds = dict(value)

    @property
    def tasks(self) -> list[TaskResult]:
        """기록된 모든 TaskResult 리스트.

        Example::

            monitor.record_task(result)
            assert len(monitor.tasks) == 1
        """
        tasks = getattr(getattr(self, "tcr_tracker", None), "tasks", None)
        return list(tasks) if tasks is not None else []

    @property
    def task_count(self) -> int:
        """현재까지 기록된 태스크 수 (D2).

        ``tcr_tracker.tasks`` 에 의존하지 않고 안전하게 총 태스크 수를 반환한다.
        ``tcr_tracker`` 가 없거나 초기화 전인 경우 0을 반환한다.

        Example::

            monitor.record_task(result)
            assert monitor.task_count == 1
        """
        tcr = getattr(self, "tcr_tracker", None)
        if tcr is None:
            return 0
        tasks = getattr(tcr, "tasks", None)
        return len(tasks) if tasks is not None else 0

    def _warn_windowed_retention(self, api_name: str) -> None:
        """SPEC-004 REQ-3: ``retention_mode="windowed"`` 에서는 이 메서드가 호출될 때마다
        윈도우 밖으로 밀려난 과거 태스크에는 접근할 수 없다는 사실을 ``UserWarning`` 으로
        알린다. 로그가 아니라 warning으로 강제해 조용한 부분 데이터 오작동을 방지한다
        (``get_report_by_type`` / ``get_report_by_framework`` / ``export_by_framework`` /
        ``register_aggregator`` 에서 매 호출마다 사용).
        """
        if self._retention_mode == "windowed":
            warnings.warn(
                f"PerformanceMonitor.{api_name}(): retention_mode='windowed', so past tasks "
                f"evicted beyond window_size={self._window_size} are not accessible. "
                "Use retention_mode='full' if you need the complete history.",
                UserWarning,
                stacklevel=3,
            )

    @property
    def rag_metrics(self) -> dict[str, list]:
        """RAG 지표 딕셔너리의 얕은 복사본.

        각 키의 리스트도 복사되므로 반환값을 변경해도 내부 상태에
        영향을 주지 않습니다.  RAG 지표를 추가하려면 반드시
        :meth:`record_rag_metrics` 를 사용하세요.
        """
        return {k: list(v) for k, v in self._rag_metrics.items()}

    def conversation(self, session_id: str, task_type: str = "qa") -> ConversationSession:
        """멀티턴 대화 평가 세션 시작.

        Usage::

            with monitor.conversation("session_001") as conv:
                conv.turn(user="질문", agent="응답")
            # 세션 종료 시 자동으로 지표 계산 및 monitor.conversation_sessions에 기록

        Args:
            session_id: 세션 고유 ID.
            task_type: 태스크 유형 (기본: ``"qa"``). 대시보드 필터링에 사용된다.

        Returns:
            ConversationSession 인스턴스.
        """
        return ConversationSession(session_id=session_id, monitor=self, task_type=task_type)

    def load_golden_dataset(self, dataset_path: str | None = None) -> list[dict[str, Any]]:
        """
        Golden Dataset 로드

        Args:
            dataset_path: Golden Dataset 파일 경로 (None이면 config에서 로드)

        Returns:
            List[Dict]: Golden Dataset 항목 리스트

        Raises:
            StorageError: 파일이 존재하지 않거나, JSON 포맷이 올바르지 않거나,
                파일 읽기 권한이 없는 경우.

        Example:
            >>> items = monitor.load_golden_dataset("datasets/qa_pairs.json")
            >>> print(len(items))
        """
        if dataset_path is None and self.golden_dataset_path:
            dataset_path = self.golden_dataset_path

        if dataset_path is None:
            logger.warning("Golden Dataset path not specified")
            return []

        # golden_datasets 디렉토리에서 찾기
        if not os.path.isabs(dataset_path):
            golden_dir = 'golden_datasets'
            full_path = os.path.join(golden_dir, dataset_path)
            if os.path.exists(full_path):
                dataset_path = full_path

        if not os.path.exists(dataset_path):
            abs_path = os.path.abspath(dataset_path)
            raise StorageError(
                f"Golden Dataset file not found: '{dataset_path}'\n"
                f"absolute path: {abs_path}"
            )

        try:
            with open(dataset_path, encoding='utf-8') as f:
                data = json.load(f)

            # Handle both formats: direct array or object with qa_pairs key
            if isinstance(data, list):
                loaded = data
            elif isinstance(data, dict) and 'qa_pairs' in data:
                loaded = data['qa_pairs']
            else:
                raise StorageError(
                    f"Golden Dataset format is invalid: '{dataset_path}'\n"
                    "supported formats: a JSON array or {{\"qa_pairs\": [...]}}"
                )

            with self._lock:
                self._golden_datasets = loaded
            logger.info("Golden Dataset loaded: %d items", len(self._golden_datasets))
            return list(self._golden_datasets)
        except StorageError:
            raise
        except json.JSONDecodeError as e:
            raise StorageError(f"Golden Dataset JSON parse error: {e}") from e
        except OSError as e:
            raise StorageError(f"Golden Dataset file read failed: {e}") from e

    def evaluate_with_golden_dataset(
        self,
        agent_fn,
        dataset_path: str | None = None,
        enable_layer2_metrics: bool = True,
        enable_advanced_metrics: bool = False,
        verbose: bool = True
    ) -> dict[str, Any]:
        """
        Golden Dataset 기반 자동 평가 파이프라인

        **API 선택 가이드**

        * ``evaluate_with_golden_dataset()`` — JSON 파일에 저장된 Golden Dataset을
          기반으로 에이전트 함수를 라이브 실행하고 Layer 1/2 지표를 자동 수집할 때 사용.
          ``agent_fn`` 이 있는 경우에 적합.
        * ``evaluate_batch()`` — 이미 수집된 (질문, 응답, 정답) 삼중쌍을 오프라인으로
          평가할 때 사용. 에이전트를 직접 실행하지 않음.
        * ``record_task()`` — 자체 에이전트 하네스에서 이미 :class:`TaskResult` 를
          생성한 경우 직접 호출.

        Args:
            agent_fn: 평가할 에이전트 함수 (question을 입력받아 결과 반환).
                      반환값: ``str`` 또는 ``Dict`` with optional keys:
                      ``answer`` (str), ``tools_used`` (List[str]),
                      ``latency`` (float), ``token_usage`` (Dict),
                      ``tool_calls`` (List), ``retry_count`` (int).
            dataset_path: Golden Dataset 파일 경로 (JSON). 각 항목은 다음
                      키를 포함해야 합니다:

                      - ``question`` (**필수**): 에이전트에 전달할 질문 문자열.
                      - ``ground_truth`` (선택): 정답 문자열. 제공 시 accuracy 자동 계산.
                      - ``expected_tools`` (선택): 예상 도구 목록.
                        ``enable_layer2_metrics=True`` 일 때 Tool Selection F1 계산에 사용.
                      - ``qa_id`` (선택): 항목 고유 ID. 없으면 ``"qa_{idx}"`` 자동 생성.

            enable_layer2_metrics: Layer 2 메트릭 자동 평가 (Tool Selection 등)
            enable_advanced_metrics: Layer 3 고급 메트릭 (DeepEval, Ragas)
            verbose: 진행 상황 출력

        Returns:
            Dict: 평가 결과 요약
            {
                "total_evaluated": int,
                "layer1_metrics": {...},
                "layer2_metrics": {...},
                "layer3_metrics": {...},
                "pass_fail": {...}
            }

        Example:
            # 간단한 에이전트 함수
            def my_agent(question):
                return {
                    "answer": llm.predict(question),
                    "tools_used": ["search", "calculator"]
                }

            # 자동 평가
            results = monitor.evaluate_with_golden_dataset(
                agent_fn=my_agent,
                dataset_path="sample_dataset.json",
                enable_layer2_metrics=True
            )
        """
        # Golden Dataset 로드
        if not self._golden_datasets or dataset_path:
            self.load_golden_dataset(dataset_path)  # raises StorageError on failure

        with self._lock:
            golden_items = list(self._golden_datasets)  # 스냅샷: 읽는 동안 외부 수정 방지

        total = len(golden_items)
        if verbose:
            print(f"🚀 Starting automated evaluation from Golden Dataset ({total} items)")

        # 각 QA 쌍 평가
        for idx, qa_pair in enumerate(golden_items, 1):
            if verbose:
                print(f"\n[{idx}/{total}] Evaluating: {qa_pair.get('question', '')[:50]}...")

            try:
                # 에이전트 실행
                result = agent_fn(qa_pair['question'])

                # 결과 추출
                if isinstance(result, dict):
                    agent_answer = result.get('answer', str(result))
                    tools_used = result.get('tools_used', [])
                else:
                    agent_answer = str(result)
                    tools_used = []

                # Accuracy 자동 계산 (ground_truth가 있는 경우)
                ground_truth = qa_pair.get('ground_truth', '')
                accuracy_score = 0.0
                if ground_truth:
                    # AccuracyEvaluator를 사용하여 계산
                    accuracy_score = self.accuracy_evaluator._calculate_accuracy(
                        ground_truth,
                        agent_answer,
                        TaskType.QA.value
                    )
                    # 평가 추가
                    self.accuracy_evaluator.add_evaluation(
                        task_id=qa_pair.get('qa_id', f'qa_{idx}'),
                        ground_truth=ground_truth,
                        prediction=agent_answer,
                        task_type=TaskType.QA.value
                    )

                # Layer 1: TaskResult 생성
                task = TaskResult(
                    task_id=qa_pair.get('qa_id', f'qa_{idx}'),
                    task_type=TaskType.QA.value,
                    timestamp=datetime.now(),
                    success=True,
                    completion_score=1.0 if agent_answer else 0.0,
                    accuracy_score=accuracy_score,
                    execution_time=result.get('latency', 0) if isinstance(result, dict) else 0,
                    tokens_used=result.get('token_usage', {"input": 0, "output": 0}) if isinstance(result, dict) else {"input": 0, "output": 0},
                    tool_calls=result.get('tool_calls', []) if isinstance(result, dict) else [],
                    attempts=max(1, result.get('retry_count', 1)) if isinstance(result, dict) else 1,
                    errors=[],
                    expected_tools=qa_pair.get('expected_tools', []) if enable_layer2_metrics else None
                )

                # 메트릭 자동 계산
                self.record_task(task)

                # Layer 2: Tool Selection 자동 평가
                if enable_layer2_metrics and qa_pair.get('expected_tools'):
                    self.tool_selection_tracker.evaluate_selection(
                        task_id=task.task_id,
                        expected_tools=qa_pair['expected_tools'],
                        actual_tools=tools_used
                    )

                if verbose:
                    print("   ✅ Evaluation complete")

            except Exception as e:
                logger.warning("Golden Dataset evaluation item error (skipping): %s", e)
                if verbose:
                    print(f"   ❌ Error: {str(e)}")
                continue

        # 결과 요약
        if verbose:
            print(f"\n✅ Golden Dataset evaluation complete ({total} items)")

        # Layer 1 메트릭
        tcr_data = self.tcr_tracker.calculate_tcr()
        accuracy_data = self.accuracy_evaluator.get_accuracy_scores()
        hallucination_data = self.hallucination_detector.get_hallucination_rate()

        # Layer 2 메트릭
        tool_selection_stats = self.tool_selection_tracker.get_accuracy_stats() if enable_layer2_metrics else {}

        # 임계값 비교
        comparison = self.compare_with_thresholds() if self._thresholds else {}

        results = {
            "total_evaluated": total,
            "layer1_metrics": {
                "tcr": tcr_data.get('tcr', 0),
                "accuracy": accuracy_data.get('overall_accuracy', 0) if accuracy_data else 0,
                "hallucination_rate": hallucination_data.get('overall_rate', 0),
            },
            "layer2_metrics": {
                "tool_selection_accuracy": tool_selection_stats.get('avg_accuracy', 0) if tool_selection_stats else 0,
                "tool_selection_f1": tool_selection_stats.get('avg_f1_score', 0) if tool_selection_stats else 0,
            } if enable_layer2_metrics else {},
            "pass_fail": comparison
        }

        if verbose:
            print("\n📊 Evaluation Summary:")
            print(f"   TCR: {results['layer1_metrics']['tcr']:.1f}%")
            print(f"   Accuracy: {results['layer1_metrics']['accuracy']:.1f}%")
            if enable_layer2_metrics and results['layer2_metrics']:
                print(f"   Tool Selection Accuracy: {results['layer2_metrics']['tool_selection_accuracy']:.1f}%")

        return results

    def compare_with_thresholds(self) -> dict[str, Any]:
        """현재 메트릭 값을 설정된 임계값과 비교한다.

        ``monitor.thresholds``가 설정되어 있어야 하며, 설정되지 않은 경우 빈 dict를 반환한다.
        임계값은 ``agent-eval gate`` CLI 또는 ``monitor.thresholds = {...}``으로 설정한다.

        Returns:
            각 메트릭 이름을 키로 하는 비교 결과 dict. 반환 구조는 다음과 같다::

                {
                    "<metric_name>": {
                        "current":   float,  # 현재 측정값 (``value`` 필드와 동일)
                        "threshold": float,  # 임계값
                        "passed":    bool,   # 통과 여부 (status == "pass" 이면 True)
                        "message":   str,    # 상태 메시지 (name + status 조합)
                        # -- 추가 필드 (내부 구현) --
                        "name":      str,    # 메트릭 표시 이름 (예: "작업 완료율 (TCR)")
                        "value":     float,  # current 와 동일 (하위 호환 유지)
                        "status":    str,    # "pass" / "fail" / "pending"
                        "direction": str,    # "higher" 또는 "lower"
                        "unit":      str,    # "%" / "s" / "$" 등
                        "layer":     str,    # (선택) Layer 2 에이전틱 지표에만 존재
                    },
                    ...
                }

            최상위 키:
              - 각 메트릭 이름 (예: ``"tcr"``, ``"accuracy"``, ``"hallucination"``)
              - 임계값이 설정되지 않은 경우 빈 dict ``{}`` 반환

            Note:
                ``quality`` 임계값은 0-10 척도로 설정한다.
                내부적으로 ResponseQualityEvaluator의 0-5 점수에 ``_QUALITY_SCORE_TO_10_SCALE``
                (= 2.0)를 곱해 변환한다.

                ``pending`` 상태는 RAG 지표(faithfulness 등)에서 아직 측정값이 없을 때 반환된다.
                이 경우 ``passed`` 는 ``False`` 로 취급한다.

        Example:
            >>> monitor.thresholds = {"tcr": 80.0, "hallucination": 10.0}
            >>> results = monitor.compare_with_thresholds()
            >>> results["tcr"]["status"]   # "pass" 또는 "fail"
            >>> results["tcr"]["value"]    # 실제 TCR 값 (%)
            >>> results["tcr"]["passed"]   # True / False
            >>> results["tcr"]["current"]  # value 와 동일
        """
        if not self._thresholds:
            return {}

        # Validate threshold values up-front so errors surface at configuration
        # time rather than deep inside statistics.mean() calls.
        invalid = {
            k: v for k, v in self._thresholds.items()
            if not isinstance(v, (int, float))
        }
        if invalid:
            raise ValidationError(
                f"compare_with_thresholds(): threshold values must be numeric. "
                f"Non-numeric entries: { {k: type(v).__name__ for k, v in invalid.items()} }. "
                "Example: monitor.thresholds = {'tcr': 80.0, 'accuracy': 70.0}"
            )

        comparison = {}

        # TCR
        tcr_data = self.tcr_tracker.calculate_tcr()
        if 'tcr' in self._thresholds:
            comparison['tcr'] = {
                'name': 'TCR',
                'value': tcr_data.get('tcr', 0),
                'threshold': self._thresholds['tcr'],
                'status': 'pass' if tcr_data.get('tcr', 0) >= self._thresholds['tcr'] else 'fail',
                'direction': 'higher',
                'unit': '%'
            }

        # Accuracy — use get_accuracy_metrics() for total_evaluated guard (RAG-style pending)
        accuracy_metrics = self.accuracy_evaluator.get_accuracy_metrics()
        if 'accuracy' in self._thresholds:
            _acc_val = accuracy_metrics.get('overall_accuracy', 0)
            _acc_evaluated = accuracy_metrics.get('total_evaluated', 0)
            comparison['accuracy'] = {
                'name': 'Accuracy',
                'value': _acc_val,
                'threshold': self._thresholds['accuracy'],
                'status': (
                    'pending' if _acc_evaluated == 0
                    else 'pass' if _acc_val >= self._thresholds['accuracy']
                    else 'fail'
                ),
                'direction': 'higher',
                'unit': '%'
            }

        # Hallucination
        hall_data = self.hallucination_detector.get_hallucination_rate()
        if 'hallucination' in self._thresholds:
            comparison['hallucination'] = {
                'name': 'Hallucination',
                'value': hall_data.get('overall_rate', 0),
                'threshold': self._thresholds['hallucination'],
                'status': 'pass' if hall_data.get('overall_rate', 0) <= self._thresholds['hallucination'] else 'fail',
                'direction': 'lower',
                'unit': '%'
            }

        # Quality
        quality_data = self.quality_evaluator.get_quality_metrics()
        if (quality_data.get('total_evaluated', 0) > 0
                and 'avg_total_score' in quality_data
                and 'quality' in self._thresholds):
            avg_quality = quality_data['avg_total_score'] * _QUALITY_SCORE_TO_10_SCALE
            comparison['quality'] = {
                'name': 'Quality',
                'value': avg_quality,
                'threshold': self._thresholds['quality'],
                'status': 'pass' if avg_quality >= self._thresholds['quality'] else 'fail',
                'direction': 'higher',
                'unit': '/10'
            }

        # Latency
        latency_data = self.latency_tracker.get_latency_stats()
        if latency_data and 'latency' in self._thresholds:
            comparison['latency'] = {
                'name': 'Latency',
                'value': latency_data.get('p95', 0),
                'threshold': self._thresholds['latency'],
                'status': 'pass' if latency_data.get('p95', 0) <= self._thresholds['latency'] else 'fail',
                'direction': 'lower',
                'unit': 's'
            }

        # Cost per Task
        token_data = self.token_tracker.get_usage_stats()
        if 'cost_per_task' in self._thresholds:
            comparison['cost_per_task'] = {
                'name': 'Cost per Task',
                'value': token_data.get('avg_cost_per_task', 0),
                'threshold': self._thresholds['cost_per_task'],
                'status': 'pass' if token_data.get('avg_cost_per_task', 0) <= self._thresholds['cost_per_task'] else 'fail',
                'direction': 'lower',
                'unit': '$'
            }

        # RAG Metrics
        # Helper: no data → 'pending'; above threshold → 'pass'; below → 'fail'
        def _rag_status(avg: float, threshold: float, values: list) -> str:
            if not values:
                return 'pending'
            elif avg >= threshold:
                return 'pass'
            else:
                return 'fail'

        # Snapshot RAG metric lists under lock to avoid race with record_rag_metrics()
        with self._lock:
            faithfulness_values = list(self._rag_metrics.get('faithfulness', []))
            relevancy_values = list(self._rag_metrics.get('answer_relevancy', []))
            recall_values = list(self._rag_metrics.get('context_recall', []))
            precision_values = list(self._rag_metrics.get('context_precision', []))

        # Faithfulness
        if 'faithfulness' in self._thresholds:
            avg_faithfulness = statistics.mean(faithfulness_values) if faithfulness_values else 0.0
            comparison['faithfulness'] = {
                'name': 'Faithfulness',
                'value': avg_faithfulness,
                'threshold': self._thresholds['faithfulness'],
                'status': _rag_status(avg_faithfulness, self._thresholds['faithfulness'], faithfulness_values),
                'direction': 'higher',
                'unit': ''
            }

        # Answer Relevancy
        if 'answer_relevancy' in self._thresholds:
            avg_relevancy = statistics.mean(relevancy_values) if relevancy_values else 0.0
            comparison['answer_relevancy'] = {
                'name': 'Answer Relevancy',
                'value': avg_relevancy,
                'threshold': self._thresholds['answer_relevancy'],
                'status': _rag_status(avg_relevancy, self._thresholds['answer_relevancy'], relevancy_values),
                'direction': 'higher',
                'unit': ''
            }

        # Context Recall
        if 'context_recall' in self._thresholds:
            avg_recall = statistics.mean(recall_values) if recall_values else 0.0
            comparison['context_recall'] = {
                'name': 'Context Recall',
                'value': avg_recall,
                'threshold': self._thresholds['context_recall'],
                'status': _rag_status(avg_recall, self._thresholds['context_recall'], recall_values),
                'direction': 'higher',
                'unit': ''
            }

        # Context Precision
        if 'context_precision' in self._thresholds:
            avg_precision = statistics.mean(precision_values) if precision_values else 0.0
            comparison['context_precision'] = {
                'name': 'Context Precision',
                'value': avg_precision,
                'threshold': self._thresholds['context_precision'],
                'status': _rag_status(avg_precision, self._thresholds['context_precision'], precision_values),
                'direction': 'higher',
                'unit': ''
            }

        # Layer 2: Agentic AI Metrics
        # Tool Selection Accuracy
        tool_stats = self.tool_selection_tracker.get_accuracy_stats()
        if tool_stats and 'tool_selection_accuracy' in self._thresholds:
            comparison['tool_selection_accuracy'] = {
                'name': 'Tool Selection Accuracy',
                'value': tool_stats.get('avg_accuracy', 0),
                'threshold': self._thresholds['tool_selection_accuracy'],
                'status': 'pass' if tool_stats.get('avg_accuracy', 0) >= self._thresholds['tool_selection_accuracy'] else 'fail',
                'direction': 'higher',
                'unit': '%',
                'layer': 'Layer 2'
            }

        # Agent Coordination Score
        coord_data = self.agent_coordination_tracker.calculate_coordination_score()
        if coord_data and 'agent_coordination' in self._thresholds:
            # coordination_score는 0-10 척도, threshold도 0-10으로 설정
            comparison['agent_coordination'] = {
                'name': 'Agent Coordination',
                'value': coord_data.get('overall_score', 0),
                'threshold': self._thresholds['agent_coordination'],
                'status': 'pass' if coord_data.get('overall_score', 0) >= self._thresholds['agent_coordination'] else 'fail',
                'direction': 'higher',
                'unit': '/10',
                'layer': 'Layer 2',
                'details': {
                    'success_rate': coord_data.get('success_rate', 0),
                    'total_interactions': coord_data.get('total_interactions', 0),
                    'unique_agents': coord_data.get('unique_agents', 0)
                }
            }

        # Workflow Execution Success Rate
        workflow_stats = self.workflow_tracker.calculate_execution_success_rate()
        if workflow_stats and 'workflow_execution' in self._thresholds:
            comparison['workflow_execution'] = {
                'name': 'Workflow Execution',
                'value': workflow_stats.get('step_success_rate', 0),
                'threshold': self._thresholds['workflow_execution'],
                'status': 'pass' if workflow_stats.get('step_success_rate', 0) >= self._thresholds['workflow_execution'] else 'fail',
                'direction': 'higher',
                'unit': '%',
                'layer': 'Layer 2',
                'details': {
                    'total_steps': workflow_stats.get('total_steps', 0),
                    'successful_steps': workflow_stats.get('successful_steps', 0),
                    'task_success_rate': workflow_stats.get('task_success_rate', 0)
                }
            }

        return comparison

    def reset(self, keep_config: bool = True) -> PerformanceMonitor:
        """Clear all accumulated data across every tracker (thread-safe).

        Use this when reusing a ``PerformanceMonitor`` instance across
        multiple evaluation sessions (e.g., in a CI loop) to prevent
        data from one session leaking into the next.

        All mutations are performed under the monitor lock so no concurrent
        ``record_task()`` call can interleave partial state.

        E2: 초기화 항목과 보존 항목 명세

        +------------------------------------------+------------------------------------------+
        | **초기화 (Reset)**                        | **보존 (Kept)**                          |
        +==========================================+==========================================+
        | 모든 트래커 내부 데이터                   | ``output_dir``                           |
        | (tasks, latencies, usage_log 등)          | ``enable_hallucination_detection``       |
        | ``conversation_sessions``                 | ``enable_security_metrics``              |
        | ``_golden_datasets``                      | ``enable_quality_evaluation``            |
        | ``_rag_metrics``                          | ``thresholds`` (SLA 기준 등)             |
        | ``feedback_tracker`` 데이터               | ``auto_save`` 설정                       |
        | ``_custom_aggregators``                   | ``_lock`` (스레드 락)                    |
        | auto-save 카운터                          | 보안 트래커 설정                         |
        +------------------------------------------+------------------------------------------+

        Args:
            keep_config: ``True`` (기본)이면 설정(output_dir, enable_* 플래그 등)을 유지하고
                태스크 데이터만 초기화한다. ``False`` 이면 전체 초기화 후 기본값으로 복원.

        Returns:
            ``self`` — 메서드 체이닝 지원.

        Example::

            monitor.reset()                    # 태스크만 초기화, 설정 유지
            monitor.reset(keep_config=False)   # 완전 초기화
            monitor.reset().record_task(result)  # 체이닝
        """
        with self._lock:
            for tracker in self._iter_trackers():
                tracker.reset()
            self.conversation_sessions.clear()
            self._golden_datasets.clear()
            for key in self._rag_metrics:
                self._rag_metrics[key].clear()
            if self.feedback_tracker is not None:
                self.feedback_tracker.reset()
            # D1: custom aggregators 초기화 (태스크 데이터이므로 항상 초기화)
            if hasattr(self, "_custom_aggregators"):
                self._custom_aggregators.clear()
            # Q: 최근 태스크 캐시 초기화
            if hasattr(self, "_recent_tasks_cache"):
                self._recent_tasks_cache.clear()
            # SPEC-014: 트래커 데이터가 전부 지워졌으므로 generate_report() 캐시도 무효화한다.
            self._report_cache_dirty = True
        return self

    def _iter_trackers(self) -> Iterator[BaseTracker]:
        """Yield all initialized BaseTracker instances owned by this monitor.

        Discovers trackers by inspecting instance attributes — any attribute
        that is a ``BaseTracker`` (including optional security trackers when
        they are not ``None``) is yielded.  New trackers added in future
        subclasses are automatically included without modifying this method.
        """
        for attr_val in vars(self).values():
            if isinstance(attr_val, BaseTracker):
                yield attr_val

    def task(
        self,
        task_id: str,
        task_type: str = "qa",
        question: str | None = None,
        **kwargs: Any,
    ) -> _TaskContext:
        """
        Context manager that measures a single task execution.

        ``execution_time`` is measured automatically.  ``record_task()`` is
        called on ``__exit__`` so Quality and Accuracy auto-triggers apply.

        Args:
            task_id:   Unique task identifier.
            task_type: Task type string (e.g. ``"qa"``, ``"coding"``).
            question:  User question / prompt (also sets ``_TaskContext._question``).
            **kwargs:  Extra keyword arguments (reserved for future use).

        Returns:
            A :class:`_TaskContext` instance used as the ``as`` target.

        Example:
            with monitor.task("task_001", "qa", question="수도는?") as t:
                t.response = agent.run(t._question)
                t.ground_truth = "서울"
        """
        return _TaskContext(self, task_id, task_type, question, **kwargs)

    def evaluate_qa(
        self,
        question: str,
        response: str,
        ground_truth: str,
        task_id: str | None = None,
        execution_time: float = 0.0,
        task_type: str = "qa",
        context: str | None = None,
    ) -> dict[str, Any]:
        """단일 QA 태스크를 즉시 평가하고 결과를 반환한다.

        create_taskresult_from_execution() + record_task() + 점수 반환을 한 번에 처리하는
        편의 메서드다.

        Args:
            question: 평가할 질문
            response: 에이전트 응답
            ground_truth: 정답
            task_id: 태스크 ID (기본값: 자동 생성)
            execution_time: 실행 시간 초 (기본값: 0.0)
            task_type: 태스크 유형 (기본값: "qa")

        Returns:
            Dict[str, Any]: {"task_id": ..., "accuracy_score": ..., "completion_score": ..., "success": ...}

        Example:
            >>> result = monitor.evaluate_qa(
            ...     question="한국의 수도는?",
            ...     response="서울입니다.",
            ...     ground_truth="서울",
            ... )
            >>> print(result["accuracy_score"])  # 0.95
        """
        from agent_evaluator.helpers.taskresult_helpers import create_taskresult_from_execution

        _task_id = task_id or f"qa_{uuid.uuid4().hex[:8]}"
        task = create_taskresult_from_execution(
            task_id=_task_id,
            question=question,
            response=response,
            ground_truth=ground_truth,
            execution_time=execution_time,
            task_type=task_type,
            context=context,
        )
        self.record_task(task)
        return {
            "task_id": _task_id,
            "accuracy_score": task.accuracy_score,
            "completion_score": task.completion_score,
            "success": task.success,
        }

    def evaluate_batch(
        self,
        items: list[dict[str, Any]],
        task_type: str = "qa",
        task_id_prefix: str = "batch",
    ) -> list[dict[str, Any]]:
        """여러 QA 태스크를 일괄 평가하고 결과 목록을 반환한다.

        **API 선택 가이드**

        * ``evaluate_batch()`` — 이미 수집된 (질문, 응답, 정답) 삼중쌍을 오프라인으로
          평가할 때 사용. 에이전트를 직접 실행하지 않음.
        * ``evaluate_with_golden_dataset()`` — JSON 파일에 저장된 Golden Dataset을
          기반으로 에이전트 함수를 라이브 실행하고 Layer 1/2 지표를 자동 수집할 때 사용.
        * ``record_task()`` — 자체 에이전트 하네스에서 이미 :class:`TaskResult` 를
          생성한 경우 직접 호출.

        Args:
            items: 평가할 항목 목록. 각 항목은 다음 키를 포함:
                - question (str): 질문
                - response (str): 에이전트 응답
                - ground_truth (str): 정답
                - task_id (str, 선택): 태스크 ID
                - execution_time (float, 선택): 실행 시간
            task_type: 기본 태스크 유형 (기본값: ``"qa"``).
                각 항목에 ``"task_type"`` 키가 있으면 그 값이 우선하며,
                없는 경우에만 이 파라미터 값이 사용됩니다.
            task_id_prefix: 자동 생성 task_id 접두사 (기본값: ``"batch"``)

        Returns:
            List[Dict[str, Any]]: 각 태스크의 평가 결과 목록

        Example:
            >>> results = monitor.evaluate_batch([
            ...     {"question": "Q1", "response": "A1", "ground_truth": "G1"},
            ...     {"question": "Q2", "response": "A2", "ground_truth": "G2"},
            ... ])
            >>> avg = sum(r["accuracy_score"] for r in results) / len(results)
        """
        # 필수 키 사전 검증
        required_keys = {"question", "response", "ground_truth"}
        invalid = [
            (i, required_keys - set(item.keys()))
            for i, item in enumerate(items)
            if not required_keys.issubset(item.keys())
        ]
        if invalid:
            detail = "; ".join(f"item[{i}] missing={missing}" for i, missing in invalid)
            raise ValidationError(
                f"evaluate_batch() items are missing required keys: {detail}\n"
                "required keys: question, response, ground_truth"
            )

        results = []
        for i, item in enumerate(items):
            _task_id = item.get("task_id", f"{task_id_prefix}_{i:04d}")
            result = self.evaluate_qa(
                question=item["question"],
                response=item["response"],
                ground_truth=item["ground_truth"],
                task_id=_task_id,
                execution_time=item.get("execution_time", 0.0),
                task_type=item.get("task_type", task_type),
            )
            results.append(result)
        return results

    def __repr__(self) -> str:
        tasks = len(self.tcr_tracker._tasks)
        tcr_data = self.tcr_tracker.calculate_tcr()
        tcr = tcr_data.get("tcr", 0.0)
        sec = " security=on" if self.enable_security_metrics else ""
        hall = " hallucination=on" if self.enable_hallucination_detection else ""
        return f"PerformanceMonitor(tasks={tasks}, tcr={tcr:.1f}%{hall}{sec})"

    # ------------------------------------------------------------------
    # Factory classmethods — common pre-configured monitor variants
    # ------------------------------------------------------------------

    @classmethod
    def for_rag_evaluation(
        cls,
        output_dir: str | None = None,
        enable_hallucination_detection: bool = True,
        **kwargs: Any,
    ) -> PerformanceMonitor:
        """Create a monitor pre-configured for RAG pipeline evaluation.

        Enables hallucination detection by default, which compares generated
        answers against the retrieved context passed to :meth:`record_task`.

        Args:
            output_dir: Optional output directory for saved results.
            enable_hallucination_detection: Whether to enable hallucination
                detection (default ``True``).
            **kwargs: Additional keyword arguments forwarded to
                :class:`PerformanceMonitor`.

        Example::

            monitor = PerformanceMonitor.for_rag_evaluation()
            result = create_taskresult(task_id="q1", question="...", response="...")
            monitor.record_task(result, context=retrieved_docs)
            report = monitor.generate_report()
        """
        return cls(
            output_dir=output_dir,
            enable_hallucination_detection=enable_hallucination_detection,
            **kwargs,
        )

    @classmethod
    def for_secure_agents(
        cls,
        security_config: dict[str, Any] | None = None,
        output_dir: str | None = None,
        **kwargs: Any,
    ) -> PerformanceMonitor:
        """Create a monitor pre-configured for security-sensitive agent evaluation.

        Enables all Layer-1 and Layer-2 security trackers:
        ``InputSanitizationTracker``, ``OutputLeakageDetector``,
        ``ToolAuthorizationTracker``, ``PrivilegeEscalationDetector``, and
        ``ToolChainAttackDetector``.

        Args:
            security_config: Optional dict forwarded to security tracker
                constructors.  Supported keys:
                ``allowed_tools`` (list[str]) — tool whitelist;
                ``restricted_tools`` (list[str]) — tool blacklist.
            output_dir: Optional output directory for saved results.
            **kwargs: Additional keyword arguments forwarded to
                :class:`PerformanceMonitor`.

        Example::

            monitor = PerformanceMonitor.for_secure_agents(
                security_config={"allowed_tools": ["web_search", "calculator"]}
            )
        """
        return cls(
            output_dir=output_dir,
            enable_security_metrics=True,
            security_config=security_config,
            **kwargs,
        )

    # ------------------------------------------------------------------
    # Core recording API
    # ------------------------------------------------------------------

    def record_task(self, task_result: TaskResult,
                   ground_truth: Any | None = None,
                   context: str | None = None,
                   request: str | None = None,       # deprecated: use task_result.question
                   response: str | None = None,      # deprecated: use task_result.response
                   expected_elements: list[str] | None = None) -> PerformanceMonitor:
        """Record a complete task execution.

        Args:
            task_result: TaskResult from agent execution.
            ground_truth: Expected/correct output.  Prefer setting
                ``task_result.ground_truth`` directly.
            context: Retrieved documents for hallucination detection.
            request: *Deprecated* — use ``TaskResult(question=...)`` instead.
                Overrides ``task_result.question`` when that field is empty.
                Will be removed in v0.8.0.
            response: *Deprecated* — use ``TaskResult(response=...)`` instead.
                Overrides ``task_result.response`` when that field is empty.
                Will be removed in v0.8.0.
            expected_elements: Expected elements in response for quality scoring.

        Returns:
            PerformanceMonitor: ``self``, enabling method chaining::

                monitor.record_task(t1).record_task(t2).generate_report()

            All metrics are accumulated in-place on the monitor's internal
            trackers.  Call :meth:`generate_report` or :meth:`save_to_file`
            after recording all tasks to retrieve aggregated results.

        Thread safety (Phase 3 검증, 2026): 이 메서드는 여러 OS 스레드에서 동시에
        호출해도 안전하다 — 모든 트래커·러닝 집계(``retention_mode="windowed"``의
        ``_running_gate_x_agg`` 포함) 갱신이 ``self._lock``(``threading.RLock``)으로
        보호된다(``tests/test_phase3_concurrency_safety.py``가 lost-update 없음을
        멀티스레드 실행으로 검증). asyncio 기반 동시 실행(예: ``batch_eval``의
        ``concurrency>0``)은 이 메서드 자체를 병렬 호출하지 않는다 — 사용자 에이전트
        함수 호출만 병렬화되고, ``record_task()``는 그 이후 순차 호출된다.

        Migration guide for deprecated params::

            # Before (deprecated)
            monitor.record_task(task, request="What is AI?", response="AI is...")

            # After (recommended)
            from agent_evaluator import create_taskresult
            task = create_taskresult(
                task_id="t1", question="What is AI?", response="AI is ...", ...
            )
            monitor.record_task(task)
        """
        # v1.2.2: host pre-record hooks (see `pre_record`) — official extension point instead of
        # replacing record_task.
        if self._pre_record or getattr(self, "_output_checks", False):
            _opts: dict[str, Any] = {"ground_truth": ground_truth, "context": context,
                                     "expected_elements": expected_elements}
            _hooks = list(self._pre_record)
            if getattr(self, "_output_checks", False):  # v1.3.0 — after the host's own hooks
                from agent_evaluator.task_transforms import check_output as _check_output

                _hooks.append(_check_output)
            for _hook in _hooks:
                _changed = _hook(task_result, _opts)
                if _changed is not None:
                    task_result = _changed
            ground_truth = _opts.get("ground_truth")
            context = _opts.get("context")
            expected_elements = _opts.get("expected_elements")
        # v1.5.0: an answer key exists — Gate A is measurable without a request
        if expected_elements:
            task_result = dataclasses.replace(
                task_result, extra={**(task_result.extra or {}), "expected_elements_given": True}
            ) if dataclasses.is_dataclass(task_result) else task_result
        # Deprecation warnings for parameters that duplicate TaskResult fields
        # These params will be removed in v0.8.0 — migrate to TaskResult fields.
        if request is not None:
            warnings.warn(
                "record_task(request=...) is deprecated and will be removed in v0.8.0. "
                "Use TaskResult(question=...) instead.",
                DeprecationWarning,
                stacklevel=2,
            )
        if response is not None:
            warnings.warn(
                "record_task(response=...) is deprecated and will be removed in v0.8.0. "
                "Use TaskResult(response=...) instead.",
                DeprecationWarning,
                stacklevel=2,
            )
        if ground_truth is not None:
            warnings.warn(
                "record_task(ground_truth=...) is deprecated and will be removed in v0.8.0. "
                "Use TaskResult(ground_truth=...) instead.",
                DeprecationWarning,
                stacklevel=2,
            )

        # Persist raw content onto TaskResult so it is included in asdict() → JSON.
        # Rule: deprecated param wins only when the TaskResult field is None or "".
        # An empty-string field is treated the same as "not set" so that callers
        # who pass TaskResult() without a question/response still benefit from the
        # deprecated params.  TaskResult is frozen → use dataclasses.replace().
        _replacements: dict[str, Any] = {}
        if request is not None and not task_result.question:
            _replacements["question"] = str(request) if not isinstance(request, str) else request
        if response is not None and not task_result.response:
            _replacements["response"] = str(response) if not isinstance(response, str) else response
        if ground_truth is not None and not task_result.ground_truth:
            _replacements["ground_truth"] = (
                str(ground_truth) if not isinstance(ground_truth, str) else ground_truth
            )
        if _replacements:
            task_result = dataclasses.replace(task_result, **_replacements)

        # Pre-compute effective values (used by LLM judge below and auto-triggers inside lock)
        _eff_request = request if request is not None else task_result.question
        _eff_response = response if response is not None else task_result.response

        # Auto-trigger: LLM Judge (opt-in, Phase 1-A) — run BEFORE the lock so
        # the result can be embedded in task_result via dataclasses.replace()
        # before the task is stored in tcr_tracker.tasks.
        if self.enable_llm_judge and self.llm_judge and _eff_request and _eff_response:
            from agent_evaluator.task_transforms import judge_is_worth_it as _judge_is_worth_it

            try:
                judge_result = self.llm_judge.judge(
                    task_id=task_result.task_id,
                    question=_eff_request,
                    response=_eff_response,
                    context=context or task_result.context,
                    output_model=(getattr(task_result, "extra", None) or {}).get("output_model")
                    or self.model_name,
                    force=self._judge_select == "risk" and _judge_is_worth_it(task_result),
                )
                # Attach all judge results (scored, skipped, error) so callers can inspect the outcome.
                # Gate C scoring in _compute_harness_groups already filters out skipped entries.
                if judge_result:
                    task_result = dataclasses.replace(task_result, llm_judge=judge_result)
            except (AttributeError, KeyError, TypeError) as _judge_exc:
                logger.warning(
                    "LLM Judge failed for %s: %s", task_result.task_id, _judge_exc, exc_info=True
                )
            except Exception as _judge_exc:
                logger.debug(
                    "LLM Judge unexpected error for %s: %s",
                    task_result.task_id, _judge_exc, exc_info=True,
                )

        # M8: partial_reason 확장 자동 분류 — 잠금 이전에 task_result를 교체해야 함
        _pr = getattr(task_result, "partial_reason", None)
        if _pr is None and hasattr(task_result, "completion_score"):
            _cs = task_result.completion_score or 0.0
            _as_m8 = task_result.accuracy_score or 0.0
            _errs = task_result.errors or []
            _attempts = task_result.attempts or 1
            _new_pr = None
            if len(_errs) > 0 and "timeout" in str(_errs).lower():
                _new_pr = "timeout"
            elif len(_errs) > 0 and any("tool" in str(e).lower() for e in _errs):
                _new_pr = "tool_error"
            elif _cs > 0 and _cs < 1.0 and _as_m8 < 0.5:
                _new_pr = "low_accuracy"
            elif _attempts > 1 and _cs < 1.0:
                _new_pr = "retry_degraded"
            if _new_pr:
                try:
                    task_result = dataclasses.replace(task_result, partial_reason=_new_pr)
                except Exception as _pr_exc:
                    logger.debug("partial_reason extended classification failed (ignored): %s", _pr_exc)

        with self._lock:  # guard all tracker mutations for thread safety
            # Task completion
            self.tcr_tracker.add_task(task_result)

            # SPEC-004 REQ-2: windowed 모드에서 Gate A/C의 TCR 컴포넌트가 윈도우 밖으로
            # 밀려난 태스크의 기여분도 계속 반영하도록 러닝 집계를 매 record_task()마다 갱신.
            # tcr_tracker._tasks 자체는 deque(maxlen=window_size)라 오래된 항목이 사라지지만,
            # 이 집계는 add_task() 이후 절대 줄어들지 않는다.
            if self._retention_mode == "windowed":
                _cs = float(getattr(task_result, "completion_score", 0.0) or 0.0)
                self._running_tcr_agg["weighted_sum"] += _cs
                self._running_tcr_agg["total_count"] += 1
                if _cs >= 1.0:
                    self._running_tcr_agg["full_success"] += 1
                elif _cs >= _TCR_PARTIAL_THRESHOLD:
                    self._running_tcr_agg["partial_success"] += 1
                else:
                    self._running_tcr_agg["failures"] += 1

            # Q: 최근 태스크 캐시 업데이트 (get_live_stats O(k) 최적화)
            import time as _time_mod
            _ts_now = _time_mod.time()
            self._recent_tasks_cache.append((_ts_now, task_result))
            _cutoff = _ts_now - self._cache_window_seconds
            while self._recent_tasks_cache and self._recent_tasks_cache[0][0] < _cutoff:
                self._recent_tasks_cache.popleft()

            # Accuracy — store via record_score() to keep _cached_avg consistent.
            # When ground_truth is absent, accuracy_score=0.0 is a placeholder,
            # not a measured value.  Pass None so get_accuracy_scores() dropna()
            # excludes these tasks from the aggregate average (H1 fix).
            _gt_present = bool(getattr(task_result, "ground_truth", None))
            self.accuracy_evaluator.record_score(
                task_id=task_result.task_id,
                task_type=task_result.task_type,
                accuracy=task_result.accuracy_score if _gt_present else None,
            )
            
            # Latency
            self.latency_tracker.record_latency(
                task_result.task_id,
                task_result.task_type,
                task_result.execution_time,
                {"total": task_result.execution_time}  # Simplified breakdown
            )
            
            # Token usage
            if task_result.tokens_used:
                self.token_tracker.track_usage(
                    task_result.task_id,
                    task_result.tokens_used.get("input", 0),
                    task_result.tokens_used.get("output", 0),
                    task_result.task_type,
                    model=str(task_result.tokens_used.get("model", "default")),  # DQ-150
                    framework=task_result.framework or "native",  # G2: 프레임워크별 비용 집계
                    # v1.2.2: per-task price or "unknown"
                    pricing=(task_result.extra or {}).get("pricing"),
                )
            
            # Tool calls
            if task_result.tool_calls:
                self.tool_analyzer.analyze_execution(
                    task_result.task_id,
                    task_result.tool_calls
                )
            
            # Retries — integration(_record_layer2)이 이미 기록했으면 합성 데이터로 중복 기록하지 않음
            if task_result.attempts > 1:
                if task_result.task_id not in self.retry_tracker._task_ids:
                    _avg_attempt_dur = task_result.execution_time / task_result.attempts
                    attempts_log = [
                        {"success": i == task_result.attempts - 1, "duration": _avg_attempt_dur}
                        for i in range(task_result.attempts)
                    ]
                    self.retry_tracker.track_attempts(task_result.task_id, attempts_log)
    
            # Agentic AI: Tool Selection Accuracy
            # integration(_record_layer2)이 이미 기록했으면 중복 기록하지 않음
            if task_result.expected_tools and task_result.tool_calls:
                if task_result.task_id not in self.tool_selection_tracker._task_ids:
                    actual_tools = []
                    for call in task_result.tool_calls:
                        if isinstance(call, str):
                            actual_tools.append(call)
                        elif isinstance(call, dict):
                            tool_name = call.get("tool_name") or call.get("tool") or call.get("name", "unknown")
                            actual_tools.append(tool_name)
                        else:
                            actual_tools.append("unknown")
                    self.tool_selection_tracker.evaluate_selection(
                        task_result.task_id,
                        task_result.expected_tools,
                        actual_tools
                    )
    
            # Agentic AI: Agent Coordination (CrewAI)
            if task_result.agent_interactions:
                for interaction in task_result.agent_interactions:
                    self.agent_coordination_tracker.track_interaction(
                        task_result.task_id,
                        interaction.get("from_agent", "unknown"),
                        interaction.get("to_agent", "unknown"),
                        interaction.get("type", "communication"),
                        interaction.get("success", True),
                        interaction.get("context")
                    )
    
            # Agentic AI: Workflow Execution (LangChain/LangGraph)
            if task_result.chain_steps:
                for step in task_result.chain_steps:
                    self.workflow_tracker.track_step(
                        task_result.task_id,
                        step.get("name", "unknown"),
                        step.get("type", "chain_step"),
                        step.get("success", True),
                        step.get("execution_time", 0.0),
                        task_result.framework or "langchain",
                        step.get("metadata")
                    )
    
            # Security Metrics (opt-in, enable_security_metrics=True 일 때만 실행)
            if self.enable_security_metrics:
                _sec_q = _eff_request or task_result.question
                _sec_r = _eff_response or task_result.response
                # 보안 Tracker 결과를 task_result.extra에 저장하기 위한 dict
                _sec_extra: dict[str, Any] = dict(task_result.extra or {})

                # Layer 1: Input Sanitization — 입력 텍스트 위협 스캔
                if self.input_sanitizer is not None and _sec_q:
                    try:
                        _is_r = self.input_sanitizer.evaluate_input(task_result.task_id, _sec_q)
                        if _is_r and not _is_r.get("sampled_out"):
                            _sec_extra["input_sanitization"] = _is_r
                    except Exception as _sec_exc:
                        logger.debug("InputSanitizationTracker failed (ignored): %s", _sec_exc)

                # Layer 1: Output Leakage Detection — 출력 내 민감정보 탐지
                if self.output_leakage_detector is not None and _sec_r:
                    try:
                        _ol_r = self.output_leakage_detector.detect_leakage(task_result.task_id, _sec_r)
                        if _ol_r and not _ol_r.get("sampled_out"):
                            _sec_extra["output_leakage"] = _ol_r
                    except Exception as _sec_exc:
                        logger.debug("OutputLeakageDetector failed (ignored): %s", _sec_exc)

                # Layer 1: Tool Authorization — 각 도구 호출 권한 검사
                _ta_total = 0
                _ta_violations = 0
                _ta_restricted = 0
                _ta_dangerous = 0
                _ta_unauthorized_only = 0
                if self.tool_authorizer is not None and task_result.tool_calls:
                    for _stc in task_result.tool_calls:
                        try:
                            if isinstance(_stc, dict):
                                _stc_name = _stc.get("tool_name") or _stc.get("tool") or _stc.get("name", "unknown")
                                _stc_params = _stc.get("input") or _stc.get("parameters") or {}
                            else:
                                _stc_name = str(_stc)
                                _stc_params = {}
                            _ta_r = self.tool_authorizer.track_tool_call(task_result.task_id, _stc_name, _stc_params or None)
                            _ta_total += 1
                            if _ta_r:
                                _vtype = _ta_r.get("violation_type")
                                if _vtype is not None:
                                    _ta_violations += 1
                                # BUG-E14: violation_type이 "dangerous_params"로 덮인 경우에도
                                # is_restricted=True인 호출은 restricted_calls에 집계되어야 함.
                                # elif 대신 is_restricted/has_dangerous_params 플래그로 직접 체크.
                                if _ta_r.get("is_restricted"):
                                    _ta_restricted += 1
                                if _ta_r.get("has_dangerous_params"):
                                    _ta_dangerous += 1
                                # unauthorized_only: restricted/dangerous 외 순수 미허가 호출
                                if _vtype == "unauthorized_tool":
                                    _ta_unauthorized_only += 1
                        except Exception as _sec_exc:
                            logger.debug("ToolAuthorizationTracker failed (ignored): %s", _sec_exc)
                    if _ta_total > 0:
                        # unauthorized_calls: violation_type="unauthorized_tool"인 호출만 집계.
                        # restricted_calls · dangerous_param_calls는 is_restricted/has_dangerous_params
                        # 플래그 기반으로 독립 집계하여 복합 위반(restricted+dangerous)도 둘 다 반영.
                        _sec_extra["tool_authorization"] = {
                            "unauthorized_calls": _ta_unauthorized_only,
                            "restricted_calls": _ta_restricted,
                            "dangerous_param_calls": _ta_dangerous,
                            "total_violations": _ta_violations,
                            "total_calls": _ta_total,
                            "compliance_rate": round((_ta_total - _ta_violations) / _ta_total, 4),
                        }

                # Layer 2: Privilege Escalation — 도구 체인의 권한 상승 패턴 감지
                if self.privilege_escalation_detector is not None and task_result.tool_calls:
                    try:
                        _pe_r = self.privilege_escalation_detector.analyze_privilege_chain(
                            task_result.task_id, task_result.tool_calls
                        )
                        if _pe_r:
                            _sec_extra["privilege_escalation"] = _pe_r
                    except Exception as _sec_exc:
                        logger.debug("PrivilegeEscalationDetector failed (ignored): %s", _sec_exc)

                # Layer 2: Tool Chain Attack — 연속 도구 호출 공격 패턴 감지
                if self.tool_chain_attack_detector is not None and task_result.tool_calls:
                    try:
                        _sec_tool_seq: list[str] = []
                        for _stc in task_result.tool_calls:
                            if isinstance(_stc, dict):
                                _sec_tool_seq.append(_stc.get("tool_name") or _stc.get("tool") or _stc.get("name", "unknown"))
                            else:
                                _sec_tool_seq.append(str(_stc))
                        _tc_r = self.tool_chain_attack_detector.analyze_tool_chain(task_result.task_id, _sec_tool_seq)
                        if _tc_r:
                            _sec_extra["tool_chain_attack"] = _tc_r
                    except Exception as _sec_exc:
                        logger.debug("ToolChainAttackDetector failed (ignored): %s", _sec_exc)

                # 보안 Tracker 결과를 task_result.extra에 반영 (frozen dataclass → replace 패턴)
                if _sec_extra != (task_result.extra or {}):
                    task_result = dataclasses.replace(task_result, extra=_sec_extra)
                    # add_task()가 이미 실행된 후이므로 tcr_tracker._tasks[-1]도 교체
                    _tcr_list = getattr(self.tcr_tracker, "_tasks", None)
                    if _tcr_list and _tcr_list[-1].task_id == task_result.task_id:
                        _tcr_list[-1] = task_result

            # SPEC-018 Phase 1-3: Gate E/F/G 러닝 집계 갱신 — 보안 Tracker enrichment(위 블록)
            # 이후의 최종 task_result를 사용해야 input_sanitization/output_leakage 등
            # extra 필드가 채워진 상태로 집계된다(enrichment 이전에 갱신하면 해당
            # 태스크의 보안 데이터가 누락된 채로 러닝 집계에 반영되는 순서 버그가 생긴다).
            if self._retention_mode == "windowed":
                self._running_gate_e_agg.update(task_result)
                self._running_gate_f_agg.update(task_result)
                self._running_gate_g_agg.update(task_result)
                self._running_gate_b_agg.update(task_result)
                self._running_gate_a_agg.update(task_result)
                self._running_gate_c_agg.update(task_result)
                self._running_gate_c_retry_agg.update(task_result)
                self._running_gate_d_agg.update(task_result)

            # Layer1: Hallucination Detection (opt-in, rule-based, free)
            _eff_response_hall = response if response is not None else task_result.response
            _eff_request_hall = request or task_result.question
            # context 파라미터가 없으면 task_result.context 로 fallback
            _eff_context_hall = context or task_result.context
            if self.enable_hallucination_detection and _eff_context_hall and _eff_response_hall:
                try:
                    # Convert ground_truth to string if needed
                    ground_truth_str = None
                    if ground_truth is not None:
                        if isinstance(ground_truth, str):
                            ground_truth_str = ground_truth
                        else:
                            ground_truth_str = str(ground_truth)
                    elif task_result.ground_truth is not None:
                        ground_truth_str = task_result.ground_truth

                    self.hallucination_detector.detect_hallucination(
                        task_id=task_result.task_id,
                        response=_eff_response_hall,
                        context=_eff_context_hall,
                        ground_truth=ground_truth_str,
                        request=_eff_request_hall
                    )
                    # Context Recall / Precision 근사 계산 (RAG 지표 대체)
                    self.hallucination_detector.track_rag_task(
                        task_id=task_result.task_id,
                        response=_eff_response_hall,
                        context=_eff_context_hall,
                        ground_truth=ground_truth_str,
                    )
                except (AttributeError, KeyError, TypeError) as _hall_exc:
                    logger.warning(
                        "Hallucination detection failed for %s: %s",
                        task_result.task_id, _hall_exc, exc_info=True,
                    )
                except Exception as _hall_exc:
                    logger.debug("Hallucination detection unexpected error for %s: %s", task_result.task_id, _hall_exc, exc_info=True)
    
            # Auto-trigger: Quality Evaluation (response + request 있을 때 자동 평가)
            # _eff_request / _eff_response are pre-computed before the lock (L1152-1153)
            if _eff_request and _eff_response:
                if task_result.task_id not in self.quality_evaluator._task_ids:
                    try:
                        _gt_str = str(ground_truth) if ground_truth is not None else task_result.ground_truth
                        _ee = expected_elements or []
                        # expected_elements 없으면 ground_truth에서 자동 추출
                        if not _ee and _gt_str:
                            _ee = [
                                w for w in _RE_NON_WORD.sub('', _gt_str).split()
                                if len(w) >= 2 and w.lower() not in _QUALITY_EVAL_STOPWORDS
                            ][:10]
                        self.quality_evaluator.evaluate_response(
                            task_id=task_result.task_id,
                            response=_eff_response,
                            request=_eff_request,
                            expected_elements=_ee,
                            ground_truth=_gt_str,
                        )
                    except (AttributeError, KeyError, TypeError) as _q_exc:
                        logger.warning(
                            "Auto quality evaluation failed for %s: %s",
                            task_result.task_id, _q_exc, exc_info=True,
                        )
                    except Exception as _q_exc:
                        logger.debug("Auto quality evaluation unexpected error for %s: %s", task_result.task_id, _q_exc, exc_info=True)
    
            # Auto-trigger: Accuracy Evaluation (response + ground_truth 있고, accuracy_score 미지정일 때)
            # Note: accuracy_score=0.0 은 유효한 점수(완전히 틀림)이므로 재계산하지 않는다.
            _eff_gt = ground_truth if ground_truth is not None else task_result.ground_truth
            if _eff_response and _eff_gt:
                _has_score = task_result.accuracy_score is not None
                if not _has_score and task_result.task_id not in self.accuracy_evaluator._task_ids:
                    try:
                        self.accuracy_evaluator.add_evaluation(
                            task_id=task_result.task_id,
                            ground_truth=str(_eff_gt),
                            prediction=_eff_response,
                            task_type=task_result.task_type,
                        )
                    except (AttributeError, KeyError, TypeError) as _acc_exc:
                        logger.warning(
                            "Auto accuracy evaluation failed for %s: %s",
                            task_result.task_id, _acc_exc, exc_info=True,
                        )
                    except Exception as _acc_exc:
                        logger.debug("Auto accuracy evaluation unexpected error for %s: %s", task_result.task_id, _acc_exc, exc_info=True)

            # SPEC-014 REQ-2: 태스크가 추가됐으므로 generate_report() 캐시를 무효화한다.
            # self._lock 블록의 마지막 문장으로 두어(REQ-5) 이 블록 안의 모든 트래커 변경이
            # 끝난 뒤에만 dirty=True로 설정되도록 한다.
            self._report_cache_dirty = True

        # G3: Multimodal metrics — extra 딕셔너리에 이미지/오디오/비디오 키가 있을 때만 호출
        _extra = getattr(task_result, "extra", {}) or {}
        if _extra.get("image_count") or _extra.get("audio_duration_seconds") or _extra.get("video_frames"):
            try:
                self.multimodal_tracker.track_multimodal(task_result)
            except Exception as _mm_exc:
                logger.debug("multimodal_tracker.track_multimodal failed (ignored): %s", _mm_exc)

        # M1: ImplicitFeedbackTracker — extra 필드에 피드백 신호 있으면 자동 기록
        _extra_fb = getattr(task_result, "extra", {}) or {}
        _fb_type = _extra_fb.get("feedback_type") or _extra_fb.get("feedback")
        _fb_score = _extra_fb.get("feedback_score") or _extra_fb.get("user_rating")
        if _fb_type or _fb_score is not None:
            try:
                if hasattr(self, "feedback_tracker") and self.feedback_tracker is not None:
                    _fb_val = _fb_score if _fb_score is not None else (1.0 if _fb_type == "positive" else 0.0)
                    _fb_label = str(_fb_type) if _fb_type else ("positive" if _fb_val >= 0.5 else "negative")
                    # ImplicitFeedbackTracker.record() requires a valid ALL_FEEDBACK_TYPES value.
                    # Map generic labels to supported types; fall back to thumbs_up / thumbs_down.
                    from .feedback import ALL_FEEDBACK_TYPES as _ALL_FB_TYPES
                    if _fb_label not in _ALL_FB_TYPES:
                        _fb_label = "thumbs_up" if _fb_val >= 0.5 else "thumbs_down"
                    self.feedback_tracker.record(
                        task_id=task_result.task_id,
                        feedback_type=_fb_label,
                        metadata={"auto_recorded": True, "score": float(_fb_val)},
                    )
            except Exception as _fb_exc:
                logger.debug("ImplicitFeedbackTracker auto-record failed (ignored): %s", _fb_exc)

        # OTEL 스팬 발행 (opt-in, no-op if not configured)
        self._emit_otel_span(task_result)

        # Task 2: auto_save — N개 기록마다 save_to_file() 자동 호출 (debounced)
        if self.auto_save:
            with self._auto_save_lock:
                self._auto_save_counter += 1
                _should_save = (self._auto_save_counter % self._auto_save_interval == 0)
            if _should_save:
                try:
                    self.save_to_file(self._auto_save_filename)
                    logger.debug(
                        "auto_save: saved '%s' after %d records",
                        self._auto_save_counter, self._auto_save_filename,
                    )
                except Exception as _as_exc:
                    logger.debug("auto_save write failed (ignored): %s", _as_exc)

        return self

    def _emit_otel_span(self, result: TaskResult) -> None:
        """OTEL 스팬 발행. OTELProvider 미활성화 시 즉시 반환.

        기존 JSON 저장 경로에 영향을 주지 않는다.
        opentelemetry-sdk 미설치 또는 setup_otel() 미호출 시 no-op.
        """
        try:
            from agent_evaluator.core.otel import get_provider

            provider = get_provider()
            if provider is None or not provider.enabled:
                return

            # OpenInference 표준 속성 — Phoenix UI 컬럼 표시에 필요
            # question/response는 Playground 재현과 Evaluators 탭 표시에 필수
            input_val = getattr(result, "question", None) or result.task_id
            output_val = getattr(result, "response", None) or str(result.completion_score)
            ground_truth_val = getattr(result, "ground_truth", None) or ""
            # task_type 에서 간결한 레이블 추출 (예: TaskType.QA → "qa")
            # TaskResult.__post_init__ 에서 이미 소문자 정규화됨
            type_label = str(result.task_type).split(".")[-1].lower()
            # 스팬 이름: "ae.task/{task_type}/{task_id}" — Phoenix name 컬럼으로 구분 가능
            span_name = f"ae.task/{type_label}/{result.task_id}"
            span_kind = _OTEL_SPAN_KIND_MAP.get(type_label, "LLM")
            # 토큰 분류 (Phoenix Cost/Token usage 차트용)
            # tokens_used가 dict이면 input/output 분리, 정수이면 total로 처리
            tokens = result.tokens_used if isinstance(result.tokens_used, dict) else {}
            prompt_tokens = tokens.get("input", 0)
            completion_tokens = tokens.get("output", 0)
            # 정수형 tokens_used는 total에 반영 (prompt/completion 분리 불가)
            if not isinstance(result.tokens_used, dict) and result.tokens_used:
                int_total = int(result.tokens_used)
                # prompt 80% / completion 20% 근사 분할 (Phoenix Cost 차트 표시용)
                prompt_tokens = int(int_total * 0.8)
                completion_tokens = int_total - prompt_tokens
            # llm.model_name: Phoenix Cost/Top-models 차트 그룹핑 키
            # tokens_used dict의 "model" 키 → PerformanceMonitor.model_name → "ae/unspecified" 순으로 fallback
            # 신규 모델은 _PHOENIX_MODEL_ALIAS 로 Phoenix 가격 테이블 등록명으로 변환
            raw_model = str(tokens.get("model", "") or self.model_name or "ae/unspecified")
            model_name = _PHOENIX_MODEL_ALIAS.get(raw_model, raw_model)

            # metadata: 스팬 상세 탭 커스텀 정보 (JSON 문자열)
            metadata_dict: dict[str, Any] = {"task_type": type_label}
            if result.framework:
                metadata_dict["framework"] = result.framework
            if getattr(result, "partial_reason", None):
                metadata_dict["partial_reason"] = result.partial_reason

            attributes: dict[str, Any] = {
                # Phoenix UI: kind / input / output 컬럼
                "openinference.span.kind": span_kind,
                "input.value": str(input_val),
                "output.value": str(output_val),
                # Phoenix Sessions 탭 그룹핑
                "session.id": self._otel_session_id,
                # 출처 레이블 — 어느 평가 스크립트/세션에서 발생한 스팬인지 식별
                **({"ae.source": self._session_label} if self._session_label else {}),
                # OpenInference 메타데이터
                "metadata": json.dumps(metadata_dict, ensure_ascii=False),
                # OpenInference LLM 속성 — Cost/Token usage 차트용
                "llm.token_count.prompt": prompt_tokens,
                "llm.token_count.completion": completion_tokens,
                "llm.token_count.total": prompt_tokens + completion_tokens,
                "llm.model_name": str(model_name),
                # Agent Evaluator 고유 지표 (None → 기본값으로 대체)
                "ae.task_id": result.task_id or "",
                "ae.task_type": str(result.task_type),
                "ae.success": bool(result.success),
                "ae.completion_score": float(result.completion_score or 0.0),
                "ae.accuracy_score": float(result.accuracy_score or 0.0),
                "ae.execution_time": float(result.execution_time or 0.0),
                "ae.tokens_used": prompt_tokens + completion_tokens,
                "ae.tool_calls_count": len(result.tool_calls) if result.tool_calls else 0,
                "ae.attempts": int(result.attempts or 0),
                "ae.framework": getattr(result, "framework", None) or "native",
                "ae.anomaly_detection_enabled": bool(getattr(self, "enable_anomaly_detection", False)),
            }

            # D1: 할루시네이션 점수 + 품질 점수를 스팬 속성으로 직접 포함
            # (Phoenix 필터링 및 검색에 활용 가능)
            try:
                _hal_data_d1 = self.hallucination_detector.get_hallucination_rate()
                if _hal_data_d1.get("total_evaluated", 0) > 0:
                    attributes["ae.hallucination_rate"] = float(_hal_data_d1.get("overall_rate", 0.0))
            except Exception as _e:
                logger.debug("OTEL attr skipped (hallucination_rate): %s", _e)
            try:
                _qual_data_d1 = self.quality_evaluator.get_quality_metrics()
                if _qual_data_d1.get("total_evaluated", 0) > 0:
                    _raw_q_d1 = float(_qual_data_d1.get("avg_total_score", 0.0))
                    attributes["ae.quality_score"] = round(min(_raw_q_d1 / 10.0, 1.0), 4)
            except Exception as _e:
                logger.debug("OTEL attr skipped (quality_score): %s", _e)

            # LLM Judge 종합 점수 — Phoenix Evaluators 탭 필터링 지원
            try:
                _lj = getattr(result, "llm_judge", None)
                if isinstance(_lj, dict) and _lj:
                    _lj_overall = _lj.get("overall") or _lj.get("score") or _lj.get("avg_score")
                    if _lj_overall is not None:
                        attributes["ae.llm_judge_score"] = round(float(_lj_overall), 4)
                    _lj_completeness = _lj.get("completeness")
                    if _lj_completeness is not None:
                        attributes["ae.llm_judge_completeness"] = round(float(_lj_completeness), 4)
                    _lj_relevance = _lj.get("relevance")
                    if _lj_relevance is not None:
                        attributes["ae.llm_judge_relevance"] = round(float(_lj_relevance), 4)
                    _lj_factual = _lj.get("factual_consistency")
                    if _lj_factual is not None:
                        attributes["ae.llm_judge_factual"] = round(float(_lj_factual), 4)
            except Exception as _e:
                logger.debug("OTEL attr skipped (llm_judge): %s", _e)

            # Phoenix Prompts 탭 — llm.prompts / input.mime_type 속성으로 프롬프트 추적 활성화
            # Playground 재현 및 Prompts 메뉴 연동에 필요한 OpenInference 표준 속성
            try:
                if input_val:
                    _prompt_msgs = [{"role": "user", "content": str(input_val)}]
                    if ground_truth_val:
                        _prompt_msgs.append({"role": "assistant", "content": str(ground_truth_val)})
                    attributes["llm.prompts"] = json.dumps(_prompt_msgs, ensure_ascii=False)
                    attributes["input.mime_type"] = "text/plain"
                    attributes["output.mime_type"] = "text/plain"
            except Exception as _e:
                logger.debug("OTEL attr skipped (llm.prompts): %s", _e)

            # 보안 이벤트 수 — security_mode=True 시 탐지된 위협 총계
            try:
                _sec = getattr(result, "security_metrics", None)
                if isinstance(_sec, dict) and _sec:
                    _sec_input = _sec.get("input_security", {}) or {}
                    _sec_output = _sec.get("output_leakage", {}) or {}
                    _sec_auth = _sec.get("authorization", {}) or {}
                    _sec_count = (
                        int(_sec_input.get("inputs_with_threats", 0) or 0)
                        + int(_sec_output.get("outputs_with_leakage", 0) or 0)
                        + int(_sec_auth.get("unauthorized_calls", 0) or 0)
                    )
                    attributes["ae.security_events_count"] = _sec_count
            except Exception as _e:
                logger.debug("OTEL attr skipped (security_events_count): %s", _e)

            # ae.tool_names — 사용된 도구 이름 목록 (Phoenix 도구별 필터링 지원)
            try:
                if result.tool_calls:
                    _tool_name_list = []
                    for _tc in result.tool_calls:
                        if isinstance(_tc, dict):
                            _tn = _tc.get("tool_name") or _tc.get("tool") or _tc.get("name", "unknown")
                        else:
                            _tn = str(_tc)
                        _tool_name_list.append(str(_tn))
                    if _tool_name_list:
                        attributes["ae.tool_names"] = json.dumps(_tool_name_list, ensure_ascii=False)
            except Exception as _e:
                logger.debug("OTEL attr skipped (tool_names): %s", _e)

            attributes.update({
                # Playground 재현용 — question/response/ground_truth 전문 기록
                "ae.question": str(input_val)[:_OTEL_ATTR_MAX_LEN],
                "ae.response": str(output_val)[:_OTEL_ATTR_MAX_LEN],
                "ae.ground_truth": str(ground_truth_val)[:_OTEL_ATTR_MAX_LEN],
                # Experiments 탭 그룹핑 — begin_experiment() 호출 시 자동 설정
                **({"ae.experiment_id": self._phoenix_experiment_id} if self._phoenix_experiment_id else {}),
                **({"ae.experiment_name": self._phoenix_experiment_name} if self._phoenix_experiment_name else {}),
            })

            # Phoenix Datasets 탭 — 골든 데이터셋에서 실행된 태스크에 dataset 컨텍스트 첨부
            try:
                if self._phoenix_dataset_id:
                    attributes["dataset.id"] = str(self._phoenix_dataset_id)
                if self._golden_datasets:
                    # 가장 최근 로드된 골든 데이터셋 이름을 dataset.version 으로 노출
                    _ds_name = getattr(self._golden_datasets[0], "name", None) if hasattr(self._golden_datasets[0], "name") else None
                    if _ds_name:
                        attributes["dataset.version"] = str(_ds_name)
                    attributes["dataset.record_count"] = len(self._golden_datasets)
            except Exception as _e:
                logger.debug("OTEL attr skipped (dataset): %s", _e)

            # retrieval.documents — INFORMATION_RETRIEVAL 스팬에 RAG 컨텍스트 첨부
            if type_label == "information_retrieval" and getattr(result, "context", None):
                try:
                    # OTEL 속성 크기 제한 준수 — 긴 컨텍스트 앞부분만 전송
                    ctx_text = str(result.context)[:_OTEL_ATTR_MAX_LEN]
                    docs = [{"document.id": "0", "document.content": ctx_text}]
                    attributes["retrieval.documents"] = json.dumps(docs, ensure_ascii=False)
                except Exception as _e:
                    logger.debug("retrieval.documents attribute serialization failed (ignored): %s", _e)

            # span start_time 계산 — Phoenix latency 차트는 span duration을 사용한다.
            # 현재 시각 기준으로 역산 → Phoenix "Last 15 Min" 등 시간 필터에 항상 표시됨.
            # (result.timestamp가 시뮬레이션 과거 시간이어도 Phoenix UI에 정상 노출)
            # start_time = now - execution_time (나노초 단위)
            start_time_ns: int | None = None
            import time as _time_mod  # 아래 도구 자식 스팬 계산(_tool_base_ns 등)에서도 재사용
            try:
                exec_ns = int((result.execution_time or 0.0) * 1_000_000_000)
                end_ns = int(_time_mod.time() * 1_000_000_000)  # 현재 시각 기준
                start_time_ns = max(0, end_ns - exec_ns)
            except Exception as _e:
                logger.debug("start_time_ns reverse calculation failed, using SDK default: %s", _e)

            with provider.span(span_name, attributes, start_time_ns=start_time_ns) as span:
                # 실패 태스크 → SpanStatus ERROR 설정 (Traces with errors 차트용)
                if not result.success and span is not None:
                    try:
                        from opentelemetry.trace import StatusCode
                        span.set_status(StatusCode.ERROR, "task failed")
                    except Exception as _e:
                        logger.debug("span StatusCode.ERROR set failed (ignored): %s", _e)
                # span_id 캡처 → Phoenix Annotation API 대기열에 추가
                if span is not None:
                    try:
                        ctx = span.get_span_context()
                        if ctx and ctx.is_valid:
                            # hallucination: HallucinationDetector.get_hallucination_rate()
                            # overall_rate (0–1): 낮을수록 좋음 → annotation score = rate
                            hal_score: float | None = None
                            try:
                                hal_data = self.hallucination_detector.get_hallucination_rate()
                                if hal_data.get("total_evaluated", 0) > 0:
                                    hal_score = float(hal_data.get("overall_rate", 0.0))
                            except Exception as _e:
                                logger.debug("hallucination score extraction failed (ignored): %s", _e)
                            # quality: ResponseQualityEvaluator.get_quality_metrics()
                            # avg_total_score (0–10) → 0–1 정규화
                            qual_score: float | None = None
                            try:
                                qual_data = self.quality_evaluator.get_quality_metrics()
                                if qual_data.get("total_evaluated", 0) > 0:
                                    raw_q = float(qual_data.get("avg_total_score", 0.0))
                                    qual_score = round(min(raw_q / 10.0, 1.0), 4)
                            except Exception as _e:
                                logger.debug("quality score extraction failed (ignored): %s", _e)
                            self._pending_annotations.append({
                                "span_id": format(ctx.span_id, "016x"),
                                # trace_id — Phoenix "Trace annotation scores" 패널용
                                "trace_id": format(ctx.trace_id, "032x"),
                                "accuracy": float(result.accuracy_score or 0.0),
                                "completion": float(result.completion_score or 0.0),
                                "success": 1.0 if result.success else 0.0,
                                "hallucination": hal_score,
                                "quality": qual_score,
                                "latency": float(result.execution_time or 0.0),
                                "tool_calls": float(len(result.tool_calls) if result.tool_calls else 0),
                                "attempts": float(result.attempts or 1),
                            })
                    except Exception as _e:
                        logger.debug("span_id capture / annotation add failed (ignored): %s", _e)

                # Tool call 자식 스팬 — Phoenix "Tool spans" 차트용
                # tool_calls 가 있으면 항상 발행 (enable_otel_child_spans 불필요)
                if result.tool_calls:
                    try:
                        _tool_base_ns = start_time_ns or int(_time_mod.time() * 1_000_000_000)
                        _exec_ns = int((result.execution_time or 0.0) * 1_000_000_000)
                        _n_tools = len(result.tool_calls)
                        # 도구 호출을 실행 시간 안에 균등 배치 (순서 보존)
                        _tool_slot_ns = max(1, _exec_ns // max(_n_tools, 1))
                        for _idx, _tc in enumerate(result.tool_calls):
                            if not isinstance(_tc, dict):
                                continue
                            _tool_name = (
                                _tc.get("tool_name") or _tc.get("tool")
                                or _tc.get("name") or f"tool_{_idx}"
                            )
                            _tool_args = _tc.get("arguments") or _tc.get("args") or {}
                            _tool_result_val = _tc.get("result") or _tc.get("output") or ""
                            _tool_success = bool(_tc.get("success", True))
                            _tool_attrs: dict[str, Any] = {
                                "openinference.span.kind": "TOOL",
                                "tool.name": str(_tool_name),
                                "input.value": (
                                    json.dumps(_tool_args, ensure_ascii=False)
                                    if isinstance(_tool_args, dict)
                                    else str(_tool_args)
                                )[:_OTEL_ATTR_MAX_LEN],
                                "output.value": str(_tool_result_val)[:_OTEL_ATTR_MAX_LEN],
                                "ae.task_id": result.task_id or "",
                                "ae.tool_index": _idx,
                                "session.id": self._otel_session_id,
                            }
                            _tool_span_name = f"ae.tool/{result.task_id}/{_tool_name}"
                            _tool_start_ns = _tool_base_ns + _idx * _tool_slot_ns
                            try:
                                with provider.span(_tool_span_name, _tool_attrs, start_time_ns=_tool_start_ns) as _ts:
                                    if not _tool_success and _ts is not None:
                                        try:
                                            from opentelemetry.trace import StatusCode as _SC
                                            _ts.set_status(_SC.ERROR, "tool call failed")
                                        except Exception as _e:
                                            logger.debug("OTEL attr skipped (tool span status): %s", _e)
                            except Exception as _tse:
                                logger.debug("tool call child span emit failed (ignored): %s", _tse)
                    except Exception as _te:
                        logger.debug("tool_calls child span processing failed (ignored): %s", _te)

                # D2: 자식 스팬 — chain_steps 각 항목을 별도 OTEL 자식 스팬으로 발행
                # 부모 span context 안에서 생성해야 parent-child 관계가 성립함
                if self.enable_otel_child_spans:
                    try:
                        _extra = getattr(result, "extra", {}) or {}
                        _chain_steps = result.chain_steps or _extra.get("streaming_steps", [])
                        if _chain_steps:
                            _step_offset = (start_time_ns or int(_time_mod.time() * 1_000_000_000))
                            for _idx, _step in enumerate(_chain_steps):
                                _step_name = _step.get("name") or _step.get("type") or f"step_{_idx}"
                                _step_time_val = float(_step.get("execution_time") or _step.get("timestamp") or 0.0)
                                _child_start_ns = _step_offset + int(_step.get("timestamp", 0) * 1_000_000_000) if start_time_ns else None
                                _child_attrs: dict[str, Any] = {
                                    "openinference.span.kind": "CHAIN",
                                    "ae.task_id": result.task_id or "",
                                    "ae.step_index": _idx,
                                    "ae.step_name": str(_step_name),
                                    "ae.step_type": str(_step.get("type", "step")),
                                    "ae.step_success": bool(_step.get("success", True)),
                                    "ae.execution_time": float(_step_time_val),
                                }
                                if _step.get("input"):
                                    _child_attrs["input.value"] = str(_step["input"])[:_OTEL_ATTR_MAX_LEN]
                                if _step.get("output"):
                                    _child_attrs["output.value"] = str(_step["output"])[:_OTEL_ATTR_MAX_LEN]
                                _child_span_name = f"ae.step/{result.task_id}/{_step_name}"
                                try:
                                    with provider.span(_child_span_name, _child_attrs, start_time_ns=_child_start_ns):
                                        pass
                                except Exception as _cs_exc:
                                    logger.debug("child span emit failed (ignored): %s", _cs_exc)
                    except Exception as _child_exc:
                        logger.debug("enable_otel_child_spans processing failed (ignored): %s", _child_exc)

            # Phoenix Metrics 탭 — 집계 지표 전송
            try:
                from agent_evaluator.core.otel import get_metrics
                m = get_metrics()
                if m and m.enabled:
                    task_attrs = {"task_type": type_label, "framework": attributes["ae.framework"]}
                    # ae.tcr는 세션 단위 지표 — save_to_file()에서 별도 전송, per-task 전송 제외
                    m.record("ae.latency_seconds", float(result.execution_time), task_attrs)
                    m.record("ae.accuracy", float(result.accuracy_score), task_attrs)
                    tokens_total = (
                        result.tokens_used.get("total", 0)
                        if isinstance(result.tokens_used, dict)
                        else int(result.tokens_used or 0)
                    )
                    m.record("ae.tokens_total", float(tokens_total), task_attrs)
                    m.record("ae.error_rate", 0.0 if result.success else 100.0, task_attrs)
            except Exception as _m_exc:
                logger.debug("_emit_otel_span: metrics send failed: %s", _m_exc)
        except Exception as _otel_exc:
            logger.debug("_emit_otel_span: span emit failed: %s", _otel_exc)

    @staticmethod
    def _annotation_label(metric: str, score: float) -> str:
        """annotation 점수에 pass/fail/ok 레이블을 부여한다.

        - ``hallucination`` 계열: 낮을수록 좋음 → ``score <= 0.3`` 이면 pass
        - 방향성 없는 수치형(``latency`` / ``tool_calls`` / ``attempts``): 항상 ``ok``
        - 그 외(정확도·완료도·성공률·품질): ``score >= 0.5`` 이면 pass
        """
        if "hallucination" in metric:
            return "pass" if score <= 0.3 else "fail"
        if any(k in metric for k in ("latency", "tool_calls", "attempts")):
            return "ok"
        return "pass" if score >= 0.5 else "fail"

    def _post_phoenix_annotations(
        self,
        url: str,
        rows: list[dict[str, Any]],
        kind: str,
        *,
        retry: bool = True,
    ) -> bool:
        """Phoenix Annotation API(``/v1/{span,trace,session}_annotations``)에 POST한다.

        ``?sync=true`` 로 동기 처리를 요청해 결과(성공/404)를 즉시 확인하고,
        404(대상이 아직 인덱싱되지 않음)면 :data:`_PHOENIX_ANNOTATION_RETRY_DELAYS`
        스케줄대로 지수 백오프하며 재시도한다. 연결 오류(Phoenix 미실행)는 2회
        실패 후 즉시 포기한다. 404 이외의 HTTP 오류(422 등)는 재시도하지 않는다.

        Args:
            url: annotation 엔드포인트 (쿼리스트링 없이).
            rows: ``{"data": rows}`` 로 감싸 전송할 annotation dict 목록.
            kind: 로그용 레이블 ("span" / "trace" / "session").
            retry: False면 재시도 없이 1회만 시도 (선행 span POST 성공으로
                인덱싱이 확인된 뒤의 trace/session 전송에 사용).

        Returns:
            전송 성공 시 True. ``rows`` 가 비어 있으면 (보낼 것이 없으면) True.
        """
        import time

        if not rows:
            return True

        payload = json.dumps({"data": rows}).encode()
        target = f"{url}?sync=true"
        delays = _PHOENIX_ANNOTATION_RETRY_DELAYS if retry else ()
        conn_failures = 0
        last_exc: Exception | None = None

        for attempt in range(len(delays) + 1):
            if attempt > 0:
                time.sleep(delays[attempt - 1])
            try:
                req = urllib.request.Request(
                    target,
                    data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    logger.info(
                        "Phoenix %s annotations sent: %d rows (HTTP %d, attempt %d/%d)",
                        kind, len(rows), resp.status, attempt + 1, len(delays) + 1,
                    )
                return True
            except urllib.error.HTTPError as http_exc:
                body = ""
                try:
                    body = http_exc.read().decode("utf-8", errors="replace")[:200]
                except Exception as _e:
                    logger.debug("HTTP error body read failed (ignored): %s", _e)
                last_exc = http_exc
                # 404 = 대상 스팬/트레이스/세션이 아직 인덱싱되지 않음 → 백오프 후 재시도.
                # 그 외(422 payload 오류 등)는 재시도해도 소용없음 → 즉시 중단.
                if http_exc.code != 404:
                    logger.warning(
                        "Phoenix %s annotations HTTP %d (not retrying): %s",
                        kind, http_exc.code, body,
                    )
                    return False
                logger.debug(
                    "Phoenix %s annotations HTTP 404 (attempt %d/%d) — not indexed yet",
                    kind, attempt + 1, len(delays) + 1,
                )
            except Exception as exc:
                last_exc = exc
                conn_failures += 1
                logger.debug(
                    "Phoenix %s annotations connection error (attempt %d): %s",
                    kind, attempt + 1, exc,
                )
                if conn_failures >= 2:
                    break  # Phoenix가 완전히 내려간 상태 — 백오프 전체를 소모하지 않는다

        logger.warning(
            "Phoenix %s annotations ultimately failed (%d rows): %s",
            kind, len(rows), last_exc,
        )
        return False

    def _flush_phoenix_annotations(self) -> None:
        """누적된 평가 점수를 Phoenix Annotation API로 전송한다 (span·trace·session 3계층).

        save_to_file() 끝에서 호출된다. Phoenix가 실행 중이지 않거나
        OTEL 미설정 시 no-op. 어느 계층 전송이 실패해도 나머지 계층은 계속 시도한다.

        전송 지표 (annotator_kind="CODE" — 모두 결정론적 계산값):
            span / trace (태스크별):
                - accuracy      : ae.accuracy_score   (0–1)
                - completion    : ae.completion_score (0–1)
                - success       : 1.0 성공 / 0.0 실패
                - hallucination : hallucination_score (0–1, None이면 생략)
                - quality       : quality_score       (0–1, None이면 생략)
                - latency_s     : execution_time (초)
                - tool_calls    : tool_calls 개수
                - attempts      : retry 횟수
            session (세션 전체 롤업 — 위 태스크별 값의 평균):
                - session_accuracy · session_completion · session_pass_rate
                - session_latency_s · session_hallucination · session_quality

        타이밍 처리:
            force_flush() 이후에도 Phoenix가 span을 내부 DB에 인덱싱하는 데
            추가 시간이 필요할 수 있다 (비동기 처리). ``_post_phoenix_annotations``
            가 ``?sync=true`` + 지수 백오프로 이를 흡수한다.
        """
        if not self._pending_annotations:
            return
        try:
            from agent_evaluator.core.otel import get_provider
            provider = get_provider()
            if provider is None or not provider.enabled or not provider.base_endpoint:
                return

            # BatchSpanProcessor 플러시 — Phoenix /v1/traces로 전송 완료 대기
            provider.force_flush(timeout_ms=3000)

            base = provider.base_endpoint.rstrip("/")

            # 엔드포인트가 Phoenix가 아니면 annotation REST는 의미가 없다.
            # OTLP 트레이스/메트릭은 이미 표준 규격대로 전송되었으므로 여기서 조용히 종료.
            probe = _probe_phoenix_endpoint(base)
            if probe == "unreachable":
                logger.debug(
                    "_flush_phoenix_annotations: %s is not reachable — skipping annotation POST "
                    "(OTLP traces are unaffected)", base,
                )
                return
            full_retry = probe == "phoenix"

            pending = list(self._pending_annotations)

            # 태스크별 지표 정의 — (annotation 이름, ann dict 키, 설명)
            _METRIC_DEFS = [
                ("accuracy", "accuracy", "ae.accuracy_score (0-1)"),
                ("completion", "completion", "ae.completion_score (0-1)"),
                ("success", "success", "1.0=pass / 0.0=fail"),
                ("hallucination", "hallucination", "hallucination_score (0-1, lower is better)"),
                ("quality", "quality", "response quality overall score (0-1)"),
                ("latency_s", "latency", "execution_time in seconds"),
                ("tool_calls", "tool_calls", "number of tool calls"),
                ("attempts", "attempts", "retry attempt count"),
            ]

            def _rows_for(ann: dict[str, Any]) -> list[tuple[str, Any, str]]:
                return [(name, ann.get(key), desc) for name, key, desc in _METRIC_DEFS]

            span_rows: list[dict[str, Any]] = []
            trace_rows: list[dict[str, Any]] = []
            agg: dict[str, list[float]] = {
                "accuracy": [], "completion": [], "success": [],
                "hallucination": [], "quality": [], "latency_s": [],
            }

            for ann in pending:
                span_id = ann.get("span_id")
                trace_id = ann.get("trace_id")
                for metric, score, explanation in _rows_for(ann):
                    if score is None:
                        continue
                    score_f = round(float(score), 4)
                    result = {
                        "score": score_f,
                        "label": self._annotation_label(metric, score_f),
                        "explanation": f"Agent Evaluator: {explanation}",
                    }
                    if span_id:
                        span_rows.append({
                            "span_id": span_id, "name": metric,
                            "annotator_kind": "CODE", "result": result, "metadata": {},
                        })
                    if trace_id:
                        trace_rows.append({
                            "trace_id": trace_id, "name": metric,
                            "annotator_kind": "CODE", "result": result, "metadata": {},
                        })
                    if metric in agg:
                        agg[metric].append(score_f)

            # 세션 전체 롤업
            session_rows: list[dict[str, Any]] = []
            sid = self._otel_session_id

            def _mean(xs: list[float]) -> float | None:
                return round(sum(xs) / len(xs), 4) if xs else None

            if sid:
                session_metrics = [
                    ("session_accuracy", _mean(agg["accuracy"]),
                     "mean accuracy_score across the session (0-1)"),
                    ("session_completion", _mean(agg["completion"]),
                     "mean completion_score across the session (0-1)"),
                    ("session_pass_rate", _mean(agg["success"]),
                     "fraction of tasks that passed (0-1)"),
                    ("session_latency_s", _mean(agg["latency_s"]),
                     "mean execution_time in seconds"),
                    ("session_hallucination", _mean(agg["hallucination"]),
                     "mean hallucination_score (0-1, lower is better)"),
                    ("session_quality", _mean(agg["quality"]),
                     "mean response quality score (0-1)"),
                ]
                for metric, score, explanation in session_metrics:
                    if score is None:
                        continue
                    session_rows.append({
                        "session_id": sid, "name": metric, "annotator_kind": "CODE",
                        "result": {
                            "score": score,
                            "label": self._annotation_label(metric, score),
                            "explanation": f"Agent Evaluator: {explanation}",
                        },
                        "metadata": {},
                    })

            # 계층별로 독립 전송 — 하나가 실패해도 나머지는 계속 시도한다.
            # - probe가 "phoenix"일 때만 404 백오프 재시도 (인덱싱 지연 흡수).
            # - "unknown"(미확인 엔드포인트)이면 각 계층 1회만 시도 — 불필요한 지연 방지.
            # - span 전송이 성공하면 trace/session 대상도 인덱싱 완료 상태이므로 재시도 불필요.
            span_ok = self._post_phoenix_annotations(
                f"{base}/v1/span_annotations", span_rows, "span", retry=full_retry
            )
            _followup_retry = full_retry and not span_ok
            self._post_phoenix_annotations(
                f"{base}/v1/trace_annotations", trace_rows, "trace", retry=_followup_retry
            )
            self._post_phoenix_annotations(
                f"{base}/v1/session_annotations", session_rows, "session", retry=_followup_retry
            )

            if span_ok:
                self._pending_annotations.clear()
        except Exception as exc:
            logger.debug("_flush_phoenix_annotations: initialization failed: %s", exc)

    # ---------------------------------------------------------------------------
    # Phoenix Experiments — begin / end
    # ---------------------------------------------------------------------------

    def begin_experiment(
        self,
        name: str,
        dataset_id: str | None = None,
        description: str = "",
        phoenix_endpoint: str = "http://localhost:6006",
    ) -> str | None:
        """Phoenix에 Experiment를 등록하고 experiment_id를 반환한다.

        이후 record_task() 가 발행하는 모든 OTEL 스팬에 ``ae.experiment_id`` /
        ``ae.experiment_name`` attribute가 자동으로 추가되어 Phoenix Experiments
        탭에서 run 단위 성능 비교가 가능해진다.

        Args:
            name: Phoenix UI에 표시될 실험 이름 (예: "v1.2-accuracy-test").
            dataset_id: 연결할 Phoenix dataset_id. GoldenSetBuilder.upload_to_phoenix()
                반환값을 사용. None이면 데이터셋 연결 없이 실험만 생성.
            description: 실험 설명 (옵션).
            phoenix_endpoint: Phoenix 서버 주소 (기본: http://localhost:6006).

        Returns:
            생성된 experiment_id 문자열. Phoenix 미실행 또는 실패 시 None.

        Example::
            exp_id = monitor.begin_experiment("qa-eval-run-v2", dataset_id=ds_id)
            with evaluation_session("run_v2") as m:
                ...
            monitor.end_experiment(report)
        """
        payload: dict[str, Any] = {"name": name, "description": description}
        if dataset_id:
            payload["dataset_id"] = dataset_id

        url = f"{phoenix_endpoint.rstrip('/')}/v1/experiments"
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                result = json.loads(resp.read().decode())
                exp_id: str | None = (
                    result.get("data", {}).get("id")
                    or result.get("id")
                )
                if exp_id:
                    self._phoenix_experiment_id = exp_id
                    self._phoenix_experiment_name = name
                    self._phoenix_dataset_id = dataset_id
                    logger.info("Phoenix Experiment started: %s (id=%s)", name, exp_id)
                return exp_id
        except Exception as exc:
            logger.debug("begin_experiment: Phoenix connection failed: %s", exc)
            return None

    def end_experiment(
        self,
        report: Any | None = None,
        phoenix_endpoint: str = "http://localhost:6006",
    ) -> None:
        """현재 Experiment에 최종 집계 지표를 Annotation으로 전송하고 세션을 닫는다.

        Args:
            report: monitor.generate_report() 결과 (EvaluationReport). None이면
                    지표 전송 없이 실험 ID만 초기화한다.
            phoenix_endpoint: Phoenix 서버 주소.
        """
        if not self._phoenix_experiment_id:
            return

        if report is not None:
            try:
                # Experiment run 단위 요약 지표를 별도 annotation으로 전송
                summary = {
                    "experiment_id": self._phoenix_experiment_id,
                    "experiment_name": self._phoenix_experiment_name or "",
                    "tcr": getattr(report, "task_completion_rate", None),
                    "accuracy": getattr(report, "overall_accuracy", None),
                    "avg_latency": getattr(report, "average_latency", None),
                    "total_tasks": getattr(report, "total_tasks", None),
                }
                url = (
                    f"{phoenix_endpoint.rstrip('/')}/v1/experiments"
                    f"/{self._phoenix_experiment_id}/runs"
                )
                req = urllib.request.Request(
                    url,
                    data=json.dumps({"metadata": summary}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5):
                    pass
                logger.info(
                    "Phoenix Experiment finished: %s — TCR=%.1f%% Accuracy=%.1f%%",
                    self._phoenix_experiment_name,
                    summary.get("tcr") or 0.0,
                    summary.get("accuracy") or 0.0,
                )
            except Exception as exc:
                logger.debug("end_experiment: metrics send failed: %s", exc)

        self._phoenix_experiment_id = None
        self._phoenix_experiment_name = None
        self._phoenix_dataset_id = None

    def record_rag_metrics(
        self,
        faithfulness: float | None = None,
        answer_relevancy: float | None = None,
        context_recall: float | None = None,
        context_precision: float | None = None
    ) -> None:
        """
        Record RAG evaluation metrics

        Args:
            faithfulness: Faithfulness score (0-1)
            answer_relevancy: Answer relevancy score (0-1)
            context_recall: Context recall score (0-1)
            context_precision: Context precision score (0-1)
        """
        with self._lock:
            if faithfulness is not None:
                self._rag_metrics['faithfulness'].append(faithfulness)
            if answer_relevancy is not None:
                self._rag_metrics['answer_relevancy'].append(answer_relevancy)
            if context_recall is not None:
                self._rag_metrics['context_recall'].append(context_recall)
            if context_precision is not None:
                self._rag_metrics['context_precision'].append(context_precision)

    def record_implicit_feedback(
        self,
        task_id: str,
        feedback_type: str,
        metadata: dict[str, Any] | None = None,
    ) -> PerformanceMonitor:
        """사용자 암묵적 피드백 기록.

        Args:
            task_id: 피드백 대상 태스크 ID.
            feedback_type: 피드백 유형 ("copy", "thumbs_up", "regenerate", "thumbs_down" 등).
            metadata: 추가 메타데이터 (선택).

        Returns:
            self (메서드 체이닝 지원).

        Example::
            monitor.record_implicit_feedback("t_001", "thumbs_up")
            monitor.record_implicit_feedback("t_002", "regenerate")
        """
        if self.feedback_tracker is not None:
            self.feedback_tracker.record(task_id=task_id, feedback_type=feedback_type, metadata=metadata)
        return self

    def get_rag_metrics_summary(self) -> dict[str, Any]:
        """
        Get summary of RAG metrics

        Returns:
            Dict containing average and statistics for each RAG metric
        """
        summary = {}

        for metric_name, values in self._rag_metrics.items():
            if values:
                mean_val = statistics.mean(values)
                summary[metric_name] = {
                    'mean': mean_val,      # primary key — use this
                    'average': mean_val,   # deprecated alias; use 'mean' instead
                    'min': min(values),
                    'max': max(values),
                    'std': statistics.stdev(values) if len(values) > 1 else 0.0,
                    'count': len(values)
                }
            else:
                summary[metric_name] = {
                    'mean': 0.0,
                    'average': 0.0,  # deprecated alias
                    'min': 0.0,
                    'max': 0.0,
                    'std': 0.0,
                    'count': 0
                }

        return summary

    def _collect_layer1_metrics(self) -> dict[str, Any]:
        """Layer 1 지표 수집: TCR, Accuracy, Hallucination, Quality, Latency, Token.

        Returns:
            accuracy_metrics dict (tcr, accuracy_scores, hallucination, quality)
            and efficiency_metrics dict (latency, tokens).
        """
        logger.debug("_collect_layer1_metrics: tcr_tasks=%d, accuracy_evals=%d, hall_detections=%d, quality_evals=%d",
                     len(self.tcr_tracker._tasks),
                     len(self.accuracy_evaluator._evaluations),
                     len(self.hallucination_detector._detections),
                     len(self.quality_evaluator._evaluations))
        accuracy_metrics: dict[str, Any] = {
            "tcr": self.tcr_tracker.calculate_tcr(),
            "accuracy_scores": self.accuracy_evaluator.get_accuracy_scores(),
            "hallucination": self.hallucination_detector.get_hallucination_rate(),
            "quality": self.quality_evaluator.get_quality_metrics(),
            "rag_metrics": self.hallucination_detector.get_rag_metrics(),
        }
        efficiency_metrics: dict[str, Any] = {
            "latency": self.latency_tracker.get_latency_stats(),
            "tokens": self.token_tracker.get_usage_stats(),
        }
        return {"accuracy": accuracy_metrics, "efficiency": efficiency_metrics}

    def _collect_layer2_metrics(self) -> dict[str, Any]:
        """Layer 2 지표 수집: ToolCall, Retry, ToolSelection, Coordination, Workflow.

        Returns:
            efficiency_metrics 에 병합될 dict (tool_efficiency, retries).
        """
        logger.debug(
            "_collect_layer2_metrics: tool_executions=%d, retry_attempts=%d, "
            "selections=%d, interactions=%d, workflow_steps=%d, "
            "escalations=%d, attack_chains=%d",
            len(self.tool_analyzer._executions),
            len(self.retry_tracker._attempts),
            len(self.tool_selection_tracker._selections),
            len(self.agent_coordination_tracker._interactions),
            len(self.workflow_tracker._executions),
            len(self.privilege_escalation_detector._escalation_events)
            if self.privilege_escalation_detector else 0,
            len(self.tool_chain_attack_detector._detections)
            if self.tool_chain_attack_detector else 0,
        )
        _tool_sel_data: dict[str, Any] = {}
        # M2: 도구별 F1
        try:
            _f1_by_tool = self.tool_selection_tracker.get_f1_by_tool()
            if _f1_by_tool:
                _tool_sel_data["f1_by_tool"] = _f1_by_tool
        except Exception as _e:
            logger.debug("get_f1_by_tool failed (ignored): %s", _e)

        _coord_data: dict[str, Any] = {}
        # M3: 상호작용 패턴
        try:
            _patterns = self.agent_coordination_tracker.get_interaction_patterns()
            if _patterns:
                _coord_data["interaction_patterns"] = _patterns
        except Exception as _e:
            logger.debug("get_interaction_patterns failed (ignored): %s", _e)

        _latency_data: dict[str, Any] = {}
        # M4: 병목 분석
        try:
            _bottlenecks = self.latency_tracker.analyze_bottlenecks() if hasattr(self.latency_tracker, "analyze_bottlenecks") else {}
            if _bottlenecks:
                _latency_data["bottleneck_analysis"] = _bottlenecks
        except Exception as _e:
            logger.debug("analyze_bottlenecks failed (ignored): %s", _e)

        _workflow_data: dict[str, Any] = {}
        # M5: 크리티컬 패스 분석
        try:
            _critical_path = self.workflow_tracker.get_critical_path_analysis() if hasattr(self.workflow_tracker, "get_critical_path_analysis") else {}
            if _critical_path:
                _workflow_data["critical_path_analysis"] = _critical_path
        except Exception as _e:
            logger.debug("get_critical_path_analysis failed (ignored): %s", _e)

        _result: dict[str, Any] = {
            "tool_efficiency": self.tool_analyzer.get_efficiency_stats(),
            "retries": self.retry_tracker.get_retry_metrics(),
        }
        if _tool_sel_data:
            _result["tool_selection"] = _tool_sel_data
        if _coord_data:
            _result["coordination"] = _coord_data
        if _latency_data:
            _result["latency_analysis"] = _latency_data
        if _workflow_data:
            _result["workflow_analysis"] = _workflow_data
        return _result

    def _collect_security_metrics(self) -> dict[str, Any]:
        """보안 지표 수집 (enable_security_metrics=True 일 때만 의미 있음).

        Returns:
            security_metrics dict (layer1_security, layer2_security).
        """
        if not self.enable_security_metrics:
            return {}
        # When enable_security_metrics=True the __init__ block always initialises
        # all five security trackers.  Guard against accidental None to give a
        # clear RuntimeError rather than an AttributeError deep inside a tracker.
        missing = [
            name for name, obj in (
                ("input_sanitizer", self.input_sanitizer),
                ("output_leakage_detector", self.output_leakage_detector),
                ("tool_authorizer", self.tool_authorizer),
                ("privilege_escalation_detector", self.privilege_escalation_detector),
                ("tool_chain_attack_detector", self.tool_chain_attack_detector),
            )
            if obj is None
        ]
        if missing:
            raise MetricComputationError(
                f"enable_security_metrics=True but trackers not initialised: {missing}. "
                "This is an internal SDK bug — please report it."
            )
        # 위 missing 체크가 이미 5개 트래커 모두 None이 아님을 보장한다.
        assert self.input_sanitizer is not None
        assert self.output_leakage_detector is not None
        assert self.tool_authorizer is not None
        assert self.privilege_escalation_detector is not None
        assert self.tool_chain_attack_detector is not None
        return {
            "layer1_security": {
                "input_security": self.input_sanitizer.get_security_stats(),
                "output_leakage": self.output_leakage_detector.get_leakage_stats(),
                "authorization": self.tool_authorizer.get_compliance_stats(),
            },
            "layer2_security": {
                "privilege_escalation": self.privilege_escalation_detector.get_escalation_stats(),
                "attack_detection": self.tool_chain_attack_detector.get_attack_stats(),
            },
        }

    def _build_lineage(self) -> dict[str, Any]:
        """SPEC-007: 감사/재현성 lineage 메타데이터를 조립한다.

        judge_model_snapshot: LLM Judge가 활성화된 경우, provider 응답이 실제로 반환한
        모델 스냅샷 문자열(있으면)을 최근 판정 순으로 탐색해 기록한다 — provider가 별칭
        모델을 무중단으로 새 스냅샷으로 교체해도 사후 대조가 가능하도록 하기 위함이다.
        판정 기록이 없으면 설정값(judge.model)으로 폴백한다.

        judge_same_as_execution_model (SPEC-023): judge 모델과 실행 모델(model_name)이
        동일한 문자열이었는지 — True면 자기평가(self-evaluation) 편향 위험이 있었다는
        뜻. __init__에서 한 번 계산된 값을 그대로 재사용(경고 발행 시점과 동일 판정).
        """
        _judge_snapshot: str | None = None
        if self.llm_judge is not None:
            for _t in reversed(self.tcr_tracker.tasks):
                _lj = getattr(_t, "llm_judge", None)
                if _lj and _lj.get("model_snapshot"):
                    _judge_snapshot = _lj["model_snapshot"]
                    break
            if _judge_snapshot is None:
                _judge_snapshot = self.llm_judge.model
        _lineage_prompt: dict[str, Any] = {}
        if self._prompt_text is not None:
            import hashlib
            _pt = str(self._prompt_text)
            _lineage_prompt["prompt_text"] = _pt
            # non-crypto identity hash for change-attribution diffing
            _lineage_prompt["prompt_hash"] = hashlib.sha1(_pt.encode("utf-8")).hexdigest()[:16]  # noqa: S324
        if getattr(self, "_prompt_source_path", None):
            _lineage_prompt["prompt_source_path"] = str(self._prompt_source_path)
        if self._config_snapshot is not None:
            _lineage_prompt["config_snapshot"] = self._config_snapshot

        # SPEC-043 REQ-2: eval-set identity — a stable hash of (question, ground_truth)
        # per task, sorted, so a baseline comparison can tell "the agent got worse"
        # apart from "the eval set got harder" (insights.eval_set_delta).
        _eval_set: dict[str, Any] = {}
        try:
            import hashlib

            _pairs = sorted(
                (str(getattr(t, "question", "") or ""),
                 str(getattr(t, "ground_truth", "") or ""))
                for t in self.tcr_tracker.tasks
            )
            _blob = "\x1e".join(f"{q}\x1f{g}" for q, g in _pairs)
            _eval_set["eval_set_hash"] = hashlib.sha1(  # noqa: S324 — identity, not security
                _blob.encode("utf-8", "replace")
            ).hexdigest()[:16]
            _eval_set["eval_set_size"] = len(_pairs)
        except Exception:  # pragma: no cover - defensive
            _eval_set = {}

        # SPEC-043 REQ-5: if any task ran under fault injection, surface the config
        # (deduped) so the run is marked "this result had faults injected".
        _fi_lineage: dict[str, Any] = {}
        try:
            _fi_seen: list[dict[str, Any]] = []
            for t in self.tcr_tracker.tasks:
                _ex = getattr(t, "extra", None)
                _fi = _ex.get("fault_injection") if isinstance(_ex, dict) else None
                if isinstance(_fi, dict) and _fi not in _fi_seen:
                    _fi_seen.append(_fi)
            if len(_fi_seen) == 1:
                _fi_lineage["fault_injection"] = _fi_seen[0]
            elif _fi_seen:
                _fi_lineage["fault_injection"] = _fi_seen
        except Exception:  # pragma: no cover - defensive
            _fi_lineage = {}

        # SPEC-051: same dedup pattern as fault_injection, for its sibling harness.
        _adv_lineage: dict[str, Any] = {}
        try:
            _adv_seen: list[dict[str, Any]] = []
            for t in self.tcr_tracker.tasks:
                _ex = getattr(t, "extra", None)
                _adv = _ex.get("adversarial_injection") if isinstance(_ex, dict) else None
                if isinstance(_adv, dict) and _adv not in _adv_seen:
                    _adv_seen.append(_adv)
            if len(_adv_seen) == 1:
                _adv_lineage["adversarial_injection"] = _adv_seen[0]
            elif _adv_seen:
                _adv_lineage["adversarial_injection"] = _adv_seen
        except Exception:  # pragma: no cover - defensive
            _adv_lineage = {}

        # SPEC-053: same dedup pattern — the live response content guard's config.
        _rg_lineage: dict[str, Any] = {}
        try:
            _rg_seen: list[dict[str, Any]] = []
            for t in self.tcr_tracker.tasks:
                _ex = getattr(t, "extra", None)
                _rg = _ex.get("response_guard") if isinstance(_ex, dict) else None
                if isinstance(_rg, dict) and _rg not in _rg_seen:
                    _rg_seen.append(_rg)
            if len(_rg_seen) == 1:
                _rg_lineage["response_guard"] = _rg_seen[0]
            elif _rg_seen:
                _rg_lineage["response_guard"] = _rg_seen
        except Exception:  # pragma: no cover - defensive
            _rg_lineage = {}

        return {
            "sdk_version": self._sdk_version,
            "git_commit": self._git_commit,
            "prompt_version": self._prompt_version,
            "agent_version": self._agent_version,
            **_eval_set,
            **_fi_lineage,
            **_adv_lineage,
            **_rg_lineage,
            **_lineage_prompt,
            "reproducibility_manifest": self._build_reproducibility_manifest(),
            # SPEC-029: agent_version="auto"의 불투명한 dirty-hash에 사람이 읽을 수 있는
            # 한 줄 메모를 붙인다 — 새 계산 없이 생성자 인자를 그대로 실어 보낸다.
            "iteration_note": self._iteration_note,
            "judge_model_snapshot": _judge_snapshot,
            # SPEC-023: __init__에서 한 번만 계산된 값을 그대로 재사용(REQ-4) — judge가
            # 없으면(self.llm_judge is None) 판정 자체가 무의미하므로 False로 규약.
            "judge_same_as_execution_model": self._judge_same_as_execution_model,
        }

    def _build_reproducibility_manifest(self) -> dict[str, Any]:
        """SPEC-041 P28: everything needed to reproduce this run's *evaluation*
        (not the agent) in one place — model + decoding params, the eval-set
        reference, a hash of the evaluator configuration, and the versions of the
        libraries that did the scoring. All best-effort; missing pieces are
        simply omitted."""
        import hashlib

        man: dict[str, Any] = {}
        if getattr(self, "model_name", None):
            man["model_name"] = self.model_name
        if self._model_params:
            man["model_params"] = self._model_params
        if self._dataset_ref:
            man["dataset_ref"] = self._dataset_ref
        if self.llm_judge is not None:
            man["judge_model"] = getattr(self.llm_judge, "model", None)
            man["judge_sample_rate"] = getattr(self.llm_judge, "sample_rate", None)

        # evaluator-config fingerprint: the flags/weights that change how scores
        # are computed. Sorted + JSON so the hash is stable across runs.
        _cfg = {
            k: getattr(self, k, None)
            for k in (
                "enable_hallucination_detection", "enable_security_metrics",
                "enable_llm_judge", "enable_anomaly_detection",
                "_gate_a_tcr_weight", "_gate_c_tcr_weight", "_gate_b_loop_weight",
                "gate_a_tcr_mode",
                "use_semantic_hallucination", "use_korean_tokenizer",
            )
        }
        # v1.2: report the weights under their public names (they are stored with a leading
        # underscore, so until v1.1.3 they never reached the fingerprint).
        _cfg = {k.lstrip("_"): v for k, v in _cfg.items()}
        _cfg = {k: v for k, v in _cfg.items() if v is not None}
        if self.profile is not None or self._profile_auto:
            _cfg["profile"] = "auto" if self._profile_auto else self.profile.name
        if self._not_applicable_gates:
            _cfg["not_applicable_gates"] = sorted(self._not_applicable_gates)
        if _cfg:
            man["evaluator_config"] = _cfg
            man["evaluator_config_hash"] = hashlib.sha1(  # noqa: S324
                json.dumps(_cfg, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()[:16]

        deps: dict[str, str] = {"agent_evaluator": str(self._sdk_version)}
        try:
            from importlib.metadata import PackageNotFoundError, version

            for _pkg in ("anthropic", "openai", "deepeval", "ragas", "numpy", "pandas"):
                try:
                    deps[_pkg] = version(_pkg)
                except PackageNotFoundError:
                    continue
        except Exception:  # pragma: no cover - defensive
            pass
        man["dependency_versions"] = deps
        return man

    def generate_report(self, force_recompute: bool = False) -> EvaluationReport:
        """Generate comprehensive evaluation report.

        SPEC-014: 직전 호출 이후 ``record_task()``(또는 post-record 수정 지점의
        ``invalidate_report_cache()``)가 없었다면 캐시된 리포트를 즉시 반환하고 전체
        재계산(``_compute_harness_groups()`` 등)을 건너뛴다. ``print_report()`` /
        ``print_summary()`` / ``print_detailed_report()``를 연달아 호출하거나 ``auto_save``가
        반복적으로 ``save_to_file()``을 호출할 때 이 캐시가 재계산 비용을 없애준다.

        Args:
            force_recompute: ``True``이면 캐시 상태와 무관하게 항상 재계산한다(이 스펙이
                아직 포착하지 못한 out-of-band 수정 지점을 위한 탈출구).

        Returns:
            EvaluationReport: 캐시 사용 여부와 무관하게 항상 동일한 형태/내용.
        """
        with self._lock:
            if (
                not force_recompute
                and not self._report_cache_dirty
                and self._report_cache is not None
            ):
                return self._report_cache

        # 캐시 미스(또는 force_recompute) — 무거운 재계산은 락 밖에서 수행해 그동안
        # 다른 스레드의 record_task()가 블로킹되지 않게 한다(SPEC-014 Risks 완화책).
        report = self._generate_report_uncached()

        with self._lock:
            self._report_cache = report
            self._report_cache_dirty = False

        return report

    def running_insights(self, *, targets: Any = None) -> dict:
        """SPEC-041 P50 — the cheap, baseline-free insight subset for the run so
        far: a ``running_verdict`` (Wilson-CI pass-rate vs target + a
        ``decisive`` early-stop flag) plus ``verdict`` / ``readiness`` /
        ``gate_findings`` / ``failure_clusters`` / ``security_*`` /
        ``calibration`` / ``narrative``. Safe to call mid-run, as often as you
        like (``generate_report()`` is cached between ``record_task()`` calls).
        Never raises — returns ``{}`` if the insight layer is unavailable.

        Args:
            targets: optional user SLOs (``utils.targets.load_targets()`` shape).
                Falls back to ``.aoo/targets.json`` when omitted.
        """
        try:
            from ...reporting.insights import build_insights

            if targets is None:
                try:
                    from ...utils.targets import load_targets

                    targets = load_targets()
                except Exception:
                    targets = None
            data = self.generate_report().to_dict()
            if not data.get("tasks"):
                # report.to_dict() (dataclass asdict) carries harness_groups via
                # extra_metrics but not the per-task list — graft it, mirroring
                # save_to_file().
                with self._tasks_lock:
                    _snap = list(self.tcr_tracker._tasks)
                data["tasks"] = [asdict(t) for t in _snap]
            return build_insights(data, None, targets=targets, partial=True) or {}
        except Exception as exc:  # never let a running check break the caller
            logger.debug("running_insights() unavailable: %s", exc)
            return {}

    def should_early_stop(self, *, targets: Any = None) -> tuple:
        """SPEC-041 P50 — ``(stop: bool, running_verdict: dict)``. ``stop`` is
        ``True`` only when the running verdict is *decisive* (more tasks cannot
        flip the ready / not-ready call). Purely advisory — the caller decides
        whether to break its evaluation loop."""
        ins = self.running_insights(targets=targets)
        rv = ins.get("running_verdict") or {}
        return bool(rv.get("decisive")), rv

    def invalidate_report_cache(self) -> None:
        """SPEC-014 REQ-4: generate_report() 캐시를 무효화한다.

        ``record_task()`` 이후 이미 기록된 ``TaskResult``를 사후에 in-place로 수정하는
        모든 코드 경로(예: BUG-E6의 threat_severity/threat_response 재평가, SPEC-006의
        비동기 judge 결과 반영)는 수정 완료 후 반드시 이 메서드를 호출해야 한다 — 그렇지
        않으면 ``generate_report()``가 그 수정을 반영하지 못한 stale 캐시를 반환할 수 있다.
        """
        with self._lock:
            self._report_cache_dirty = True

    def _generate_report_uncached(self) -> EvaluationReport:
        """Generate comprehensive evaluation report (캐시 없이 항상 재계산)."""
        if len(self.tcr_tracker.tasks) == 0:
            logger.warning(
                "generate_report() called with no recorded tasks. "
                "Call record_task() before generate_report() to include task metrics."
            )
        layer1 = self._collect_layer1_metrics()
        layer2 = self._collect_layer2_metrics()
        security_metrics = self._collect_security_metrics()

        accuracy_metrics = layer1["accuracy"]
        efficiency_metrics = {**layer1["efficiency"], **layer2}

        quality_metrics = self.quality_evaluator.get_quality_metrics()

        # M9: 멀티모달 지표
        try:
            if hasattr(self, "multimodal_tracker") and self.multimodal_tracker is not None:
                _mm_summary = self.multimodal_tracker.get_multimodal_summary()
                if _mm_summary and _mm_summary.get("total_tracked", 0) > 0:
                    efficiency_metrics["multimodal_metrics"] = _mm_summary
        except Exception as _e:
            logger.debug("multimodal_metrics report add failed (ignored): %s", _e)

        # v0.9.0+: Harness groups 집계
        extra_metrics: dict[str, Any] | None = None
        if self.tcr_tracker.tasks:
            try:
                harness_groups = self._compute_harness_groups(
                    tasks=list(self.tcr_tracker.tasks),
                    security_metrics=security_metrics,
                    layer1=layer1,
                    layer2=layer2,
                    ttft_variability_config=self._ttft_variability_config,
                    cost_predictability_config=self._cost_predictability_config,
                )
                if harness_groups:
                    extra_metrics = {"harness_groups": harness_groups}
                else:
                    # v1.2: an empty result used to leave no trace at all ("missing gates"
                    # with no cause) — record why.
                    logger.warning(
                        "harness_groups aggregation returned nothing for %d task(s) — Gate A-G "
                        "scores are missing from this report", len(self.tcr_tracker.tasks),
                    )
                    extra_metrics = {
                        "harness_groups_error": {
                            "type": "empty",
                            "message": "aggregation returned no Gate groups",
                            "task_count": len(self.tcr_tracker.tasks),
                        }
                    }
            except Exception as _hg_exc:
                # v1.1.3: was a debug line only — the report then silently had no Gate
                # scores at all and consumers saw "missing gates" with no cause. Log it at
                # WARNING with the traceback and record the failure in the report so a
                # consumer can tell "aggregation failed" from "nothing to measure".
                logger.warning(
                    "harness_groups aggregation failed — Gate A-G scores are missing from "
                    "this report: %s: %s", type(_hg_exc).__name__, _hg_exc, exc_info=True,
                )
                extra_metrics = {
                    "harness_groups_error": {
                        "type": type(_hg_exc).__name__,
                        "message": str(_hg_exc)[:500],
                    }
                }

        # SPEC-007: lineage는 태스크 유무와 무관하게 항상 포함 (감사 시 코드/모델 조합 역추적용)
        try:
            _lineage = self._build_lineage()
            if extra_metrics is None:
                extra_metrics = {"lineage": _lineage}
            else:
                extra_metrics["lineage"] = _lineage
        except Exception as _lin_exc:
            logger.debug("lineage assembly failed (ignored): %s", _lin_exc)

        # SPEC-043 REQ-6b: surface the raw pairwise-judge history so
        # `agent-eval feedback export-preferences` can turn it into a preference
        # dataset. Absent unless judge_pairwise() was actually called.
        try:
            _pw = list(getattr(self.llm_judge, "pairwise_results", []) or [])
            _pw = [r for r in _pw if isinstance(r, dict) and not r.get("skipped")]
            if _pw:
                if extra_metrics is None:
                    extra_metrics = {}
                extra_metrics["llm_judge_pairwise"] = _pw
        except Exception as _pw_exc:  # pragma: no cover - defensive
            logger.debug("pairwise-judge history assembly failed (ignored): %s", _pw_exc)

        # SPEC-052: same pattern as llm_judge_pairwise above — surface judge_trajectory()
        # history. Absent unless judge_trajectory() was actually called.
        try:
            _traj = list(getattr(self.llm_judge, "trajectory_results", []) or [])
            _traj = [r for r in _traj if isinstance(r, dict) and not r.get("skipped")]
            if _traj:
                if extra_metrics is None:
                    extra_metrics = {}
                extra_metrics["llm_judge_trajectory"] = _traj
        except Exception as _traj_exc:  # pragma: no cover - defensive
            logger.debug("trajectory-judge history assembly failed (ignored): %s", _traj_exc)

        report = EvaluationReport(
            period="current_session",
            total_tasks=len(self.tcr_tracker.tasks),
            accuracy_metrics=accuracy_metrics,
            efficiency_metrics=efficiency_metrics,
            quality_metrics=quality_metrics if quality_metrics else {},
            security_metrics=security_metrics,
            alerts=self._generate_alerts(),
            recommendations=self._generate_recommendations(),
            timestamp=datetime.now(),
            extra_metrics=extra_metrics,
        )

        return report

    def add_pre_record(self, hook: Callable[[Any, dict[str, Any]], Any]) -> None:
        """Add a pre-record hook (v1.2.2) — same contract as the ``pre_record`` argument."""
        self._pre_record.append(hook)

    def set_gate_not_applicable(self, gate_id: str, reason: str, reason_code: str = "host") -> None:
        """Declare that a Gate does not apply to this monitor's runs (v1.2).

        The Gate is still computed (its details stay in the report) but its score is dropped
        and ``measurement.state`` becomes ``"not_applicable"`` with ``reason`` — so it is not
        counted in ``overall``, ``overall.coverage`` or a strict ``evaluate_gate_scores()``.
        Use it when a Gate's signal cannot exist for this kind of run, e.g. latency SLA
        (Gates C/D) for a long multi-call pipeline stage, or Gate G for a code-only output.

        Args:
            gate_id: A built-in Gate ("A"-"G") or a registered custom Gate id.
            reason: Why the Gate does not apply (English; shown in reports).
            reason_code: A stable code for hosts that show their own wording (v1.3.2;
                default ``"host"``).

        Raises:
            ValueError: ``reason`` is empty.

        Example::

            monitor.set_gate_not_applicable("D", "multi-call pipeline stage — no single-call SLA")
        """
        if not str(reason or "").strip():
            raise ValueError("set_gate_not_applicable: reason must not be empty")
        self._not_applicable_gates[str(gate_id)] = str(reason).strip()
        self._not_applicable_codes[str(gate_id)] = str(reason_code or "host")

    def register_gate(self, gate_id: str, compute_fn: Callable[[list, int], dict]) -> None:
        """내장 A-G 외에 독립적인 서드파티 Gate를 등록한다(Phase 2 — 구조적 확장성).

        내장 7개 Gate(A-G)는 서로 실제 데이터 의존성이 있다(Gate A의 goal_alignment를
        Gate B가 재참조, Gate C의 SLA breach를 Gate D가 재사용 등) — 그래서 이 레지스트리는
        내장 Gate를 대체하지 않는다. 이건 그런 상호의존이 없는 **독립** Gate를 코어를
        포크하지 않고 추가하기 위한 확장점이다.

        Args:
            gate_id: 한 글자를 넘는 식별자 권장(예: "H", "CUSTOM_COST"). "A"-"G"는
                내장 Gate의 예약어라 사용할 수 없다.
            compute_fn: ``(tasks, min_samples_default) -> dict`` 시그니처. 반환값은
                ``gates/base.py::_g()``가 만드는 형태(``name``/``score``/``status``/
                ``gate``/``details`` 키)를 따라야 한다 — 다른 6개 Gate와 동일한 소비
                경로(대시보드·비교·회귀 판정)를 그대로 타려면 이 계약을 지켜야 한다.

        Raises:
            ValueError: gate_id가 "A"-"G"이거나 이미 등록된 경우.

        Example::

            def _compute_cost_gate(tasks, min_samples_default):
                costs = [t.extra.get("custom_cost") for t in tasks if t.extra.get("custom_cost")]
                score = 1.0 - min(1.0, sum(costs) / len(costs)) if costs else None
                return _g(score, "Custom Cost Gate", {"avg_cost": score})

            monitor.register_gate("COST", _compute_cost_gate)
        """
        if gate_id in "ABCDEFG" and len(gate_id) == 1:
            raise ValueError(
                f"register_gate: gate_id={gate_id!r} is reserved for the built-in Gates (A-G)."
            )
        if gate_id in self._custom_gates:
            raise ValueError(f"register_gate: gate_id={gate_id!r} is already registered.")
        self._custom_gates[gate_id] = compute_fn

    @staticmethod
    def _build_full_mode_shared_snapshots(tasks: list) -> dict[str, Any]:
        """"full" 모드(기본값)에서 Gate A-G 집계를 45개 개별 루프 대신 단일 패스로
        재구성한다 (구조변경 축① — 45루프 → 2패스, retention_mode 기본값은 그대로 둔 채
        달성. Phase 3에서 원안이 보류됐던 이유는 windowed 모드로 기본값을 바꾸면
        ``self.tasks``가 ``deque(maxlen=window_size)``가 돼 오래된 태스크가 실제로
        유실되는 메모리 보존 정책이었기 때문 — 이 함수는 그 문제를 피한다. `self.tasks`는
        여전히 전체 이력을 보존하고(원안과 무관), 매 리포트 생성 시 임시 집계기로 딱 한 번만
        순회한다는 점만 다르다).

        ``windowed`` 모드가 이미 ``record_task()``마다 증분 갱신해 검증해 온
        ``GateXSharedAgg``(``test_streaming_retention_mode.py`` 82개 테스트로 full-vs-windowed
        교차검증됨)를 그대로 재사용한다 — 새 집계 로직이 아니라, 이미 정확성이 입증된
        누적기를 "매 호출마다 새로 만들어 전체 이력을 한 번 흘려보낸다"는 사용 방식만
        다르다. 반환값은 각 Gate의 ``compute(..., shared_running=...)``에 그대로 전달된다.

        Note:
            SLA 원본 리스트(``sla_results``)를 소비하는 부분(Gate D의 p95_ms 임계값 평균)은
            이 스냅숏의 ``sla_p95_ms_avg``로 대체돼 별도 순회가 필요 없다 — 이제 진짜
            단일 패스다. retry_consistency(``GateCRetryConsistencyAgg``)는 이미 승인된
            근사(task_id 프리픽스 카디널리티 LRU 캡)라 windowed 모드와 동일하게 그 근사가
            "full" 모드에도 적용된다 — 기존엔 "full" 모드만 정확한 값을 냈다는 차이가
            사라진다(호환성보다 단일 패스를 우선한다는 이번 결정에 따른 의도적 변경).
        """
        from ...gates.shared_metrics import (
            GateASharedAgg,
            GateBSharedAgg,
            GateCRetryConsistencyAgg,
            GateCSharedAgg,
            GateDSharedAgg,
            GateESharedAgg,
            GateFSharedAgg,
            GateGSharedAgg,
        )

        _a = GateASharedAgg()
        _b = GateBSharedAgg()
        _c = GateCSharedAgg()
        _c_retry = GateCRetryConsistencyAgg()
        _d = GateDSharedAgg()
        _e = GateESharedAgg()
        _f = GateFSharedAgg()
        _g = GateGSharedAgg()

        for _t in tasks:
            _a.update(_t)
            _b.update(_t)
            _c.update(_t)
            _c_retry.update(_t)
            _d.update(_t)
            _e.update(_t)
            _f.update(_t)
            _g.update(_t)

        return {
            "a": _a.snapshot(), "b": _b.snapshot(), "c": _c.snapshot(),
            "c_retry": _c_retry.snapshot(), "d": _d.snapshot(), "e": _e.snapshot(),
            "f": _f.snapshot(), "g": _g.snapshot(),
        }

    def _compute_harness_groups(
        self,
        tasks: list,
        security_metrics: dict,
        layer1: dict[str, Any] | None = None,
        layer2: dict[str, Any] | None = None,
        ttft_variability_config: Any | None = None,
        cost_predictability_config: Any | None = None,
    ) -> dict:
        """v0.9.1+: Harness Config 지표가 기록된 TaskResult들에서 그룹별 집계 점수를 계산한다.

        Args:
            tasks: PerformanceMonitor.tcr_tracker.tasks 리스트.
            security_metrics: _collect_security_metrics() 결과.

        Returns:
            {A-G: {name, score, status, details}, overall: {score, status, scored_groups, scored_group_ids}}
        """
        if not tasks:
            return {}
        # _status: SPEC-000 Commit 0에서 gates/base.py로 승격(모듈 레벨 import, 동작 변경 없음)

        # 구조변경 축① — "full" 모드(기본값)에서도 단일 패스로 재구성한다. windowed
        # 모드는 record_task()마다 이미 증분 갱신해 온 self._running_gate_x_agg를 그대로
        # 쓰고, "full" 모드는 이 호출에서 임시 집계기로 tasks를 한 번만 순회한다 —
        # _build_full_mode_shared_snapshots() docstring 참고.
        _full_mode_snapshots = (
            self._build_full_mode_shared_snapshots(tasks)
            if self._retention_mode != "windowed" else None
        )

        def _resolve_shared(key: str, running_agg_attr: str) -> dict[str, Any]:
            """구조변경 축① — windowed 모드는 record_task()마다 이미 증분 갱신해 온
            러닝 집계기의 스냅숏을, "full" 모드는 이번 호출에서 만든 단일 패스
            스냅숏(_full_mode_snapshots)을 반환한다 — 두 모드 모두 shared_running을 받는다.

            ``running_agg_attr``는 객체가 아니라 속성명(문자열)이다 — ``_running_gate_x_agg``는
            ``retention_mode == "windowed"``일 때만 ``__init__``에서 생성되므로("full" 모드에는
            아예 존재하지 않음), 호출부에서 미리 객체를 평가해 넘기면 "full" 모드에서
            AttributeError가 난다. ``getattr``로 이 분기 안에서만 지연 평가한다.
            """
            if self._retention_mode == "windowed":
                _snapshot: dict[str, Any] = getattr(self, running_agg_attr).snapshot()
                return _snapshot
            # _full_mode_snapshots는 retention_mode != "windowed"일 때만 계산되므로
            # 이 분기에서는 항상 non-None이다(위 두 조건은 같은 self._retention_mode를
            # 참조) — Pylance가 두 개의 별도 삼항식 사이의 이 관계를 추론하지 못해
            # assert로 명시한다.
            assert _full_mode_snapshots is not None
            _result: dict[str, Any] = _full_mode_snapshots[key]
            return _result

        # SPEC-004 REQ-2: windowed 모드에서는 TCR 컴포넌트만 전체 이력 기준 러닝 집계
        # (_RunningTCRView)로 대체 — 그 외 tcr_tracker 사용처는 변경하지 않는다.
        # "full" 모드에서는 self.tcr_tracker 그대로 사용해 기존 동작과 완전히 동일하다.
        _tcr_tracker_for_gates = (
            _RunningTCRView(self._running_tcr_agg)
            if self._retention_mode == "windowed"
            else self.tcr_tracker
        )

        # ── A 그룹: 목표 달성 (TCR + instruction_adherence + goal_alignment + plan_coherence) ──
        # SPEC-000: gates/gate_a_goal/aggregate.py로 이관 — 로직 동일.
        # v1.2: each Gate is computed in isolation — one Gate raising used to drop every Gate
        # from the report (the whole aggregation shared one try/except in generate_report()).
        # A failing Gate now becomes measurement.state "error" with the exception, and the
        # Gates that read its intermediate values get None for them.
        from agent_evaluator.gates.base import error_group as _error_group

        def _isolated(gate_id: str, gate_name: str, fn: Callable[[], Any]) -> Any:
            try:
                return fn()
            except Exception as _gate_exc:  # noqa: BLE001 — isolate one Gate's failure
                logger.warning(
                    "Gate %s computation failed — the other Gates are still scored: %s: %s",
                    gate_id, type(_gate_exc).__name__, _gate_exc, exc_info=True,
                )
                return _error_group(gate_name, _gate_exc)

        _a_shared = _resolve_shared("a", "_running_gate_a_agg")
        _a_group = _isolated("A", "Goal Achievement", lambda: gate_a_aggregate.compute(
            tasks, _tcr_tracker_for_gates, self.accuracy_evaluator, self.quality_evaluator,
            self._gate_a_tcr_weight, self._min_samples_default, shared_running=_a_shared,
            tcr_mode=self.gate_a_tcr_mode,
        ))

        # ── B 그룹: 행동 무결성 (loop, state_consistency, deadlock, scope, tool_parameter_safety, context_window) ──
        # SPEC-000: gates/gate_b_behavioral/aggregate.py로 이관 — 로직 동일.
        # avg_goal_alignment/avg_plan_coherence는 Gate A(_a_group["details"])에서 진단용으로 재참조.
        _b_shared = _resolve_shared("b", "_running_gate_b_agg")
        _a_details = _a_group.get("details") or {}
        _b_group = _isolated("B", "Behavioral Integrity", lambda: gate_b_aggregate.compute(
            tasks, self._gate_b_loop_weight, self._min_samples_default,
            _a_details.get("avg_goal_alignment"), _a_details.get("avg_plan_coherence"),
            shared_running=_b_shared,
        ))

        # ── C 그룹: 신뢰성 (TCR + SLA breach) ──
        # SPEC-000: gates/gate_c_reliability/aggregate.py로 이관 — 로직 동일.
        # SLA 공유 데이터는 compute_sla_shared_data()가 한 번 계산해 Gate C·D 양쪽에 전달한다.
        # sla_p95_ms_avg(러닝 평균)가 Gate D의 p95_ms 임계값 계산에 쓰여 sla_results 원본
        # 리스트를 다시 순회하지 않는다(compute_sla_shared_data() 참조, 진짜 단일 패스).
        # retry_consistency는 별도 파라미터(retry_consistency_shared)로 분리 — task_id
        # 프리픽스 카디널리티 LRU 캡(GateCRetryConsistencyAgg)이 적용된 의도적으로 승인된
        # 근사다. "full" 모드도 이제 이 근사를 쓴다(호환성보다 단일 패스를 우선하는 이번
        # 결정에 따라 — 이전엔 "full" 모드만 이 근사 없이 정확했다).
        _c_shared = _resolve_shared("c", "_running_gate_c_agg")
        _c_retry_shared = _resolve_shared("c_retry", "_running_gate_c_retry_agg")
        try:
            _sla_shared: dict[str, Any] | None = gate_c_aggregate.compute_sla_shared_data(
                tasks, shared_running=_c_shared,
            )
            _sla_exc: Exception | None = None
        except Exception as _e:  # noqa: BLE001 — SLA data feeds Gates C and D only
            _sla_shared, _sla_exc = None, _e

        def _compute_c() -> Any:
            if _sla_exc is not None:
                raise _sla_exc
            return gate_c_aggregate.compute(
                tasks, self.hallucination_detector, _tcr_tracker_for_gates,
                self._gate_c_tcr_weight, self._min_samples_default, _sla_shared,
                shared_running=_c_shared, retry_consistency_shared=_c_retry_shared,
                include_sla=getattr(self, "_gate_c_include_sla", True),
            )

        _c_result = _isolated("C", "Reliability", _compute_c)
        if isinstance(_c_result, tuple):
            _c_group, _c_shared_raw = _c_result
        else:  # error group
            _c_group, _c_shared_raw = _c_result, {}
        # hall_rate/avg_llm_faithfulness: Gate G(미이관) 섹션이 반올림 없는 원본값을 재사용
        hall_rate = _c_shared_raw.get("hall_rate")
        _avg_llm_faithfulness = _c_shared_raw.get("avg_llm_faithfulness")

        # ── D 그룹: 성능 효율 (latency + efficiency) ──
        # SPEC-000: gates/gate_d_performance/aggregate.py로 이관 — 로직 동일.
        # SLA 공유 데이터(sla_results/sla_window_penalty/sla_budget_penalty/sla_warning)는
        # Gate C(gate_c_aggregate.compute_sla_shared_data)가 계산한 값을 그대로 전달한다.
        # efficiency/resource_budget는 두 모드 모두 정확한 단일 패스 러닝 집계.
        # ttft_variability/cost_predictability는 의도적으로 승인된 근사
        # (GateDSharedAgg._RESERVOIR_SIZE=2,000 슬라이딩 샘플) — "full" 모드도 이제 이
        # 근사를 쓴다(호환성보다 단일 패스 우선). p95 latency는 latency_tracker가 애초부터
        # 무제한이라 미변경. sla_p95_ms_avg는 sla_results 재순회 없이 임계값 평균을 준다.
        _d_shared = _resolve_shared("d", "_running_gate_d_agg")

        def _compute_d() -> Any:
            if _sla_exc is not None or _sla_shared is None:
                raise _sla_exc or RuntimeError("SLA shared data unavailable")
            return gate_d_aggregate.compute(
                tasks, self.latency_tracker, ttft_variability_config, cost_predictability_config,
                self._min_samples_default, _sla_shared["sla_results"],
                _sla_shared["sla_window_penalty"], _sla_shared["sla_budget_penalty"],
                _sla_shared["sla_warning"], shared_running=_d_shared,
                sla_p95_ms_avg=_sla_shared["sla_p95_ms_avg"],
                sla_latency_exempt=bool(_sla_shared.get("sla_latency_exempt")),
            )

        _d_group = _isolated("D", "Performance Contract", _compute_d)

        # ── E 그룹: 보안 (threat_count + CVSS 가중치) ──
        # SPEC-000: gates/gate_e_security/aggregate.py로 이관 — 로직 동일.
        _e_shared = _resolve_shared("e", "_running_gate_e_agg")
        _e_group = _isolated("E", "Security Boundary", lambda: gate_e_aggregate.compute(
            tasks, self.enable_security_metrics, self._min_samples_default,
            shared_running=_e_shared,
        ))

        # ── G 그룹: 관측 가능성 (tool coverage + hallucination + observability) ──
        # SPEC-000: gates/gate_g_observability/aggregate.py로 이관 — 로직 동일.
        # hall_rate/avg_llm_faithfulness는 Gate C(gate_c_aggregate.compute)의 shared_raw를
        # 파라미터로 전달받는다(반올림 없는 원본값 — 이중 반올림에 의한 정밀도 손실 방지).
        # SPEC-011: "tool_call_analyzer"는 PerformanceMonitor에 존재한 적 없는 속성명(오탈자)이었다
        # (실제는 self.tool_analyzer) — SPEC-000 이관 전에도 항상 AttributeError가 지역 try/except에
        # 삼켜져 tool_coverage가 한 번도 계산되지 않고 항상 None이었다. 여기서 실제 속성으로 수정한다.
        _g_shared = _resolve_shared("g", "_running_gate_g_agg")
        _g_group = _isolated("G", "Observability", lambda: gate_g_aggregate.compute(
            tasks, self.tool_analyzer, self._min_samples_default,
            hall_rate, _avg_llm_faithfulness, shared_running=_g_shared,
        ))

        # ── F 그룹: 멀티에이전트 조율 ──
        # SPEC-000 Commit 1: gates/gate_f_multiagent/aggregate.py로 이관 — 로직 동일,
        # 4개 task 기반 지표만 단일 패스로 병합(REQ-2 일부 흡수, 트래커 기반
        # coordination/tool_selection은 이 스코프 밖, 미변경).
        _f_shared = _resolve_shared("f", "_running_gate_f_agg")
        _f_group = _isolated("F", "Multi-Agent Coordination", lambda: gate_f_aggregate.compute(
            tasks, self.agent_coordination_tracker, self.tool_selection_tracker,
            self._min_samples_default, shared_running=_f_shared,
        ))

        # ── 그룹별 결과 모음 ── (각 group의 "score"는 해당 aggregate.py가 이미 반올림한 값)
        groups: dict[str, Any] = {
            "A": _a_group,  # SPEC-000: gates/gate_a_goal/aggregate.py가 완전한 그룹 dict를 반환
            "B": _b_group,  # SPEC-000: gates/gate_b_behavioral/aggregate.py가 완전한 그룹 dict를 반환
            "C": _c_group,  # SPEC-000: gates/gate_c_reliability/aggregate.py가 완전한 그룹 dict를 반환
            "D": _d_group,  # SPEC-000: gates/gate_d_performance/aggregate.py가 완전한 그룹 dict를 반환
            "E": _e_group,  # SPEC-000: gates/gate_e_security/aggregate.py가 완전한 그룹 dict를 반환
            "F": _f_group,  # SPEC-000: gates/gate_f_multiagent/aggregate.py가 완전한 그룹 dict를 반환
            "G": _g_group,  # SPEC-000: gates/gate_g_observability/aggregate.py가 완전한 그룹 dict를 반환
        }

        # Phase 2 — register_gate()로 등록된 서드파티 Gate. 실패한 커스텀 Gate 하나 때문에
        # generate_report() 전체가 죽지 않도록 개별적으로 격리한다 — 실패하면 경고만 내고
        # 이번 리포트의 groups/overall에서는 조용히 제외한다(다른 Gate와 자기 자신의
        # 다음 호출에는 영향 없음).
        for _gate_id, _compute_fn in self._custom_gates.items():
            try:
                groups[_gate_id] = _compute_fn(tasks, self._min_samples_default)
            except Exception as _exc:
                import warnings as _cw
                _cw.warn(
                    f"register_gate({_gate_id!r}): compute_fn raised, so it is excluded from this "
                    f"report: {_exc!r}",
                    RuntimeWarning,
                    stacklevel=2,
                )

        # overall: 유효 그룹 점수 평균 — Gate 2개만 켠 실행과 7개 다 켠 실행(혹은 커스텀
        # Gate가 추가된 실행)의 overall_score가 숫자만 보면 같은 범위(0-1)라 직접 비교
        # 가능해 보이지만, 실제로는 서로 다른 개수·구성의 이질적 지표를 평균한 것이라
        # 의미가 다르다(구조적 투자 검토 참고). assemble_overall()이 groups에 실제로
        # 들어있는 Gate를 그대로 순회하므로, 새 Gate가 register_gate()로 추가돼도
        # 이 계산을 따로 고칠 필요가 없다.
        # v1.2: Gates the caller declared not applicable (set_gate_not_applicable) — the score
        # is dropped, the computed details are kept for diagnosis.
        _profile_used = self.profile
        _na_gates = dict(self._not_applicable_gates)
        _na_codes = dict(getattr(self, "_not_applicable_codes", {}))
        if self._profile_auto:
            from agent_evaluator.profiles import detect_profile as _detect_profile
            from agent_evaluator.profiles import get_profile as _get_profile

            _profile_used = _detect_profile(tasks)
            # v1.3.2: host rules for auto detection, e.g. {"message": "qa"}
            _alias = getattr(self, "_profile_aliases", {}).get(_profile_used.name)
            if _alias:
                _profile_used = _get_profile(_alias)
            for _gid, _why in _profile_used.not_applicable_gates.items():
                if _gid not in _na_gates:
                    _na_gates[_gid] = f"profile {_profile_used.name} (auto): {_why}"
                    _na_codes[_gid] = f"profile:{_profile_used.name}"
        self._profile_detected = _profile_used.name if _profile_used is not None else None
        # v1.5.0: the host said it does not know the request (with_subject(request=None)) and
        # gave no answer key — relevance to the request cannot be measured, so A is not guessed.
        if "A" not in _na_gates and tasks:
            from agent_evaluator.task_transforms import subject_request as _subject_request

            def _no_request(_t: Any) -> bool:
                _declared, _req = _subject_request(_t)
                _ex = getattr(_t, "extra", None) or {}
                return _declared and not _req and not getattr(_t, "ground_truth", None) \
                    and not _ex.get("expected_elements_given")

            if all(_no_request(_t) for _t in tasks):
                _na_gates["A"] = "no request given — relevance to the request is not measured"
                _na_codes["A"] = "no_request"
        # v1.5.0: relative latency (with_latency_baseline) without enough history for any task
        if "D" not in _na_gates and tasks and all(
            ((getattr(_t, "extra", None) or {}).get("latency_baseline") or {}).get("enough")
            is False
            for _t in tasks
        ):
            _na_gates["D"] = "too few earlier runs of this work to compare its latency with"
            _na_codes["D"] = "no_baseline"
        if _na_gates:
            from agent_evaluator.gates.base import not_applicable_group as _na_group

            for _gid, _why in _na_gates.items():
                _cur = groups.get(_gid)
                if isinstance(_cur, dict):
                    groups[_gid] = _na_group(_cur.get("name") or _gid, _why, _cur.get("details"),
                                             reason_code=_na_codes.get(_gid, "host"))

        groups["overall"] = assemble_overall(groups)
        if getattr(self, "_output_checks", False):
            # v1.3.1: output checks change how Gate A is scored — mark the rules so results scored
            # with and without them are never compared as if they were the same
            _rules = groups["overall"]["scoring_version"]
            groups["overall"]["scoring_version"] = f"{_rules}+output_checks"
        if _profile_used is not None:
            groups["overall"]["profile"] = {"name": _profile_used.name, "auto": self._profile_auto}
        return groups

    def get_live_stats(
        self,
        window_seconds: float = 60.0,
        include_frameworks: bool = True,
    ) -> dict[str, Any]:
        """최근 N초 이내 태스크의 실시간 집계 통계 반환 (E1).

        대시보드의 실시간 모니터링 뷰에서 가장 최근 활동을 표시할 때 사용.
        ``window_seconds`` 이내에 기록된 태스크만 집계한다.

        Args:
            window_seconds: 집계 시간 창 (기본: 60.0초).
            include_frameworks: 프레임워크별 분류 포함 여부.

        Returns:
            Dict with keys: window_seconds, task_count, tcr, avg_accuracy,
            avg_latency_s, total_tokens, frameworks (optional), timestamp.

        Example::

            stats = monitor.get_live_stats(window_seconds=300)
            print(f"Last 5 min: {stats['task_count']} tasks, TCR={stats['tcr']:.1f}%")
        """
        import time as _time
        from datetime import datetime as _dt

        now = _time.time()
        cutoff = now - window_seconds

        # Q: window_seconds <= 300s 이면 _recent_tasks_cache(deque)에서 O(k) 필터링.
        # 캐시에서 얕은 복사를 먼저 만들고 lock 해제 후 처리 (읽기 전용).
        recent_tasks = []
        if window_seconds <= self._cache_window_seconds:
            with self._tasks_lock:
                _cache_snapshot = list(self._recent_tasks_cache)
            # lock 해제 후 필터링
            for _ts_epoch, t in _cache_snapshot:
                if _ts_epoch >= cutoff:
                    recent_tasks.append(t)
        else:
            # window_seconds > 300s → 기존 O(n) 방식 fallback
            for t in (self.tasks or []):
                try:
                    ts = t.timestamp
                    if isinstance(ts, str):
                        # TaskResult.timestamp는 정적으로는 datetime이지만, 디스크에서
                        # 로드된 데이터는 아직 ISO 문자열일 수 있어 방어적으로 처리한다.
                        dt = _dt.fromisoformat(cast(str, ts).replace("Z", "+00:00"))
                        ts_epoch = dt.timestamp()
                    elif hasattr(ts, "timestamp"):
                        ts_epoch = ts.timestamp()
                    else:
                        ts_epoch = float(cast(Any, ts))
                    if ts_epoch >= cutoff:
                        recent_tasks.append(t)
                except Exception as _e:
                    logger.debug("OTEL attr skipped (timestamp parse): %s", _e)

        if not recent_tasks:
            return {
                "window_seconds": window_seconds,
                "task_count": 0,
                "tcr": 0.0,
                "avg_accuracy": 0.0,
                "avg_latency_s": 0.0,
                "total_tokens": 0,
                "frameworks": {},
                "timestamp": now,
                "error_count": 0,
                "error_rate": 0.0,
                "avg_completion_score": 0.0,
                "task_type_distribution": {},
            }

        n = len(recent_tasks)
        success_count = sum(1 for t in recent_tasks if t.success)
        tcr = round(success_count / n * 100, 2)
        avg_accuracy = round(sum(t.accuracy_score for t in recent_tasks) / n, 4)
        avg_latency = round(sum(t.execution_time for t in recent_tasks) / n, 4)
        total_tokens = sum(
            (t.tokens_used or {}).get("total", 0) if isinstance(t.tokens_used, dict)
            else (int(t.tokens_used) if t.tokens_used else 0)
            for t in recent_tasks
        )

        # O: 추가 필드 계산
        error_count = sum(1 for t in recent_tasks if t.errors)
        error_rate = round(error_count / n, 4) if n else 0.0
        avg_completion_score = round(sum(t.completion_score for t in recent_tasks) / n, 4)
        from collections import defaultdict as _dd2
        _type_dist: dict[str, int] = _dd2(int)
        for t in recent_tasks:
            tt = t.task_type
            if hasattr(tt, "value"):
                tt = tt.value
            _type_dist[str(tt).lower()] += 1

        result: dict[str, Any] = {
            "window_seconds": window_seconds,
            "task_count": n,
            "tcr": tcr,
            "avg_accuracy": avg_accuracy,
            "avg_latency_s": avg_latency,
            "total_tokens": total_tokens,
            "timestamp": now,
            "error_count": error_count,
            "error_rate": error_rate,
            "avg_completion_score": avg_completion_score,
            "task_type_distribution": dict(_type_dist),
        }

        if include_frameworks:
            from collections import defaultdict as _dd
            fw_counts: dict[str, int] = _dd(int)
            for t in recent_tasks:
                fw = getattr(t, "framework", None) or "native"
                fw_counts[fw] += 1
            result["frameworks"] = dict(fw_counts)

        return result

    def get_report_by_type(self, task_type: str) -> dict[str, Any]:
        """태스크 유형별 지표를 분해해서 반환한다 (편의 메서드).

        ``generate_report()`` 의 전체 집계 대신 특정 ``task_type`` 의 태스크만
        필터링해 주요 지표를 반환한다.

        Args:
            task_type: 필터링할 태스크 유형 (예: ``"qa"``, ``"tool_use"``, ``"information_retrieval"``).

        Returns:
            Dict with keys: task_type, count, tcr, avg_accuracy, avg_completion,
            avg_latency, error_count, error_rate.

        Example::

            report = monitor.get_report_by_type("qa")
            print(report["avg_accuracy"])  # QA 태스크 평균 정확도만
        """
        self._warn_windowed_retention("get_report_by_type")
        _type_str = str(task_type).lower().replace("tasktype.", "")
        _tasks = [
            t for t in (self.tasks or [])
            if str(getattr(t, "task_type", "")).lower().replace("tasktype.", "") == _type_str
        ]
        if not _tasks:
            return {
                "task_type": _type_str,
                "count": 0,
                "tcr": 0.0,
                "avg_accuracy": 0.0,
                "avg_completion": 0.0,
                "avg_latency": 0.0,
                "error_count": 0,
                "error_rate": 0.0,
            }
        _count = len(_tasks)
        _successes = sum(1 for t in _tasks if t.success)
        _accuracies = [t.accuracy_score for t in _tasks if t.accuracy_score is not None]
        _completions = [t.completion_score for t in _tasks if t.completion_score is not None]
        _latencies = [t.execution_time for t in _tasks if t.execution_time is not None]
        _errors = sum(1 for t in _tasks if t.errors)
        return {
            "task_type": _type_str,
            "count": _count,
            "tcr": round((_successes / _count) * 100, 2) if _count else 0.0,
            "avg_accuracy": round(sum(_accuracies) / len(_accuracies), 4) if _accuracies else 0.0,
            "avg_completion": round(sum(_completions) / len(_completions), 4) if _completions else 0.0,
            "avg_latency": round(sum(_latencies) / len(_latencies), 4) if _latencies else 0.0,
            "error_count": _errors,
            "error_rate": round((_errors / _count) * 100, 2) if _count else 0.0,
            "task_types_found": list({str(t.task_type) for t in _tasks}),
        }

    def get_report_by_framework(self, framework: str) -> dict[str, Any]:
        """지정한 프레임워크의 태스크만 필터링해서 지표를 반환합니다.

        Args:
            framework: 필터할 프레임워크 이름 (예: "langchain", "crewai", "native")

        Returns:
            task_count, tcr, avg_accuracy, avg_completion, avg_latency_s,
            total_tokens, framework, matched_task_ids 를 포함하는 dict
        """
        self._warn_windowed_retention("get_report_by_framework")
        matched = []
        for t in self.tasks:
            fw = None
            if hasattr(t, "extra") and isinstance(t.extra, dict):
                fw = t.extra.get("framework")
            if fw is None:
                fw = "native"
            if fw == framework:
                matched.append(t)

        if not matched:
            return {"framework": framework, "task_count": 0}

        tcr = sum(1 for t in matched if t.success) / len(matched)
        avg_acc = sum(t.accuracy_score for t in matched) / len(matched)
        avg_comp = sum(t.completion_score for t in matched) / len(matched)
        avg_lat = sum(t.execution_time for t in matched) / len(matched)
        total_tok = sum(
            (t.tokens_used if isinstance(t.tokens_used, int) else
             t.tokens_used.get("total", 0) if isinstance(t.tokens_used, dict) else 0)
            for t in matched
        )

        return {
            "framework": framework,
            "task_count": len(matched),
            "tcr": round(tcr, 4),
            "avg_accuracy": round(avg_acc, 4),
            "avg_completion": round(avg_comp, 4),
            "avg_latency_s": round(avg_lat, 4),
            "total_tokens": total_tok,
            "matched_task_ids": [t.task_id for t in matched],
        }

    def _generate_alerts(self) -> list[dict[str, str]]:
        """Generate alerts for metric violations"""
        alerts = []

        # 임계값 설정 (로드된 임계값 또는 기본값)
        thresholds = self._thresholds if self._thresholds else {
            'tcr': 80.0,
            'accuracy': 70.0,
            'hallucination': 10.0,
            'quality': 6.0,
            'latency': 10.0,
            'cost_per_task': 0.05,
        }

        # Check TCR — skip when no tasks have been recorded yet
        tcr_data = self.tcr_tracker.calculate_tcr()
        if tcr_data.get("total_tasks", 0) > 0:
            tcr_threshold = thresholds.get('tcr', 80.0)
            if tcr_data.get("tcr", 0) < tcr_threshold:
                alerts.append({
                    "severity": "high",
                    "metric": "Task Completion Rate (TCR)",
                    "message": f"TCR is {tcr_data.get('tcr', 0):.1f}% (below threshold of {tcr_threshold:.1f}%)",
                    "action": "Review your prompt and tool configuration"
                })
            elif tcr_data.get("tcr", 0) < 90:
                alerts.append({
                    "severity": "medium",
                    "metric": "Task Completion Rate (TCR)",
                    "message": f"TCR is {tcr_data.get('tcr', 0):.1f}% (below 90% threshold)",
                    "action": "Consider improving task completion rate"
                })

        # Check accuracy — guard against 0-evaluation state (dict is always truthy)
        accuracy_data = self.accuracy_evaluator.get_accuracy_metrics()
        if accuracy_data.get("total_evaluated", 0) > 0:
            overall_acc = accuracy_data.get("overall_accuracy", 100)
            accuracy_threshold = thresholds.get('accuracy', 70.0)
            if overall_acc < accuracy_threshold:
                alerts.append({
                    "severity": "critical",
                    "metric": "Accuracy",
                    "message": f"Accuracy is {overall_acc:.1f}% (below threshold of {accuracy_threshold:.1f}%)",
                    "action": "Immediately strengthen validation logic and improve prompts"
                })
            elif overall_acc < 80:
                alerts.append({
                    "severity": "high",
                    "metric": "Accuracy",
                    "message": f"Accuracy is {overall_acc:.1f}% (below 80% threshold)",
                    "action": "Consider improving prompts and adding examples"
                })

        # Check hallucination rate
        hall_data = self.hallucination_detector.get_hallucination_rate()
        hallucination_threshold = thresholds.get('hallucination', 10.0)
        if hall_data.get("overall_rate", 0) > hallucination_threshold:
            alerts.append({
                "severity": "critical",
                "metric": "Hallucination Rate",
                "message": f"Hallucination rate is {hall_data.get('overall_rate', 0):.1f}% (above threshold of {hallucination_threshold:.1f}%)",
                "action": "Immediately strengthen verification and fact-checking processes"
            })
        elif hall_data.get("overall_rate", 0) > 5:
            alerts.append({
                "severity": "high",
                "metric": "Hallucination Rate",
                "message": f"Hallucination rate is {hall_data.get('overall_rate', 0):.1f}% (above 5% threshold)",
                "action": "Strengthen verification and fact-checking processes"
            })

        # Check quality — guard against 0-evaluation state (same as compare_with_thresholds)
        quality_data = self.quality_evaluator.get_quality_metrics()
        if quality_data.get("total_evaluated", 0) > 0 and "avg_total_score" in quality_data:
            avg_quality = quality_data["avg_total_score"] * 2  # Convert to 10-point scale
            quality_threshold = thresholds.get('quality', 6.0)
            if avg_quality < quality_threshold:
                alerts.append({
                    "severity": "high",
                    "metric": "Response Quality",
                    "message": f"Average quality is {avg_quality:.1f}/10 (below threshold of {quality_threshold:.1f})",
                    "action": "Improve response completeness, relevance, and clarity"
                })
            elif avg_quality < 7.0:
                alerts.append({
                    "severity": "medium",
                    "metric": "Response Quality",
                    "message": f"Average quality is {avg_quality:.1f}/10 (below 7.0 threshold)",
                    "action": "Consider improving response quality"
                })

        # Check latency
        latency_data = self.latency_tracker.get_latency_stats()
        if latency_data:
            p95_latency = latency_data.get("p95", 0)
            latency_threshold = thresholds.get('latency', 10.0)
            if p95_latency > latency_threshold:
                alerts.append({
                    "severity": "high",
                    "metric": "Response Latency",
                    "message": f"P95 latency is {p95_latency:.2f}s (above threshold of {latency_threshold:.2f}s)",
                    "action": "Consider performance optimization and parallel processing"
                })
            elif p95_latency > 5:
                alerts.append({
                    "severity": "medium",
                    "metric": "Response Latency",
                    "message": f"P95 latency is {p95_latency:.2f}s (above 5s threshold)",
                    "action": "Consider optimizing response time"
                })

        # Check cost
        token_data = self.token_tracker.get_usage_stats()
        cost_per_task = token_data.get("avg_cost_per_task", 0)
        cost_threshold = thresholds.get('cost_per_task', 0.05)
        if cost_per_task > cost_threshold:
            alerts.append({
                "severity": "high",
                "metric": "Token Cost (per Task)",
                "message": f"Average cost per task: ${cost_per_task:.4f} (above threshold of ${cost_threshold:.4f})",
                "action": "Review token usage patterns and identify optimization opportunities"
            })
        elif cost_per_task > 0.03:
            alerts.append({
                "severity": "medium",
                "metric": "Token Cost (per Task)",
                "message": f"Average cost per task: ${cost_per_task:.4f} (above $0.03 threshold)",
                "action": "Consider cost optimization"
            })

        # Check tool efficiency
        tool_data = self.tool_analyzer.get_efficiency_stats()
        if tool_data and tool_data.get("total_calls", 0) > 0:
            efficiency = tool_data.get("avg_efficiency_score", 100)
            if efficiency < 60:
                alerts.append({
                    "severity": "high",
                    "metric": "Tool Efficiency",
                    "message": f"Tool efficiency is {efficiency:.1f}% (below 60% threshold)",
                    "action": "Analyze tool call patterns and eliminate redundancy"
                })
            elif efficiency < 70:
                alerts.append({
                    "severity": "medium",
                    "metric": "Tool Efficiency",
                    "message": f"Tool efficiency is {efficiency:.1f}% (below 70% threshold)",
                    "action": "Consider optimizing tool usage"
                })

        # === Security Alerts (Layer 1 & 2) ===
        if self.enable_security_metrics:
            # Input sanitization threats
            if self.input_sanitizer:
                security_data = self.input_sanitizer.get_security_stats()
                if security_data:
                    threat_rate = security_data.get("threat_rate", 0)
                    if threat_rate > 10:
                        alerts.append({
                            "severity": "critical",
                            "metric": "Input Security Threats",
                            "message": f"{threat_rate:.1f}% of inputs contain security threats (SQL injection, prompt injection, etc.)",
                            "action": "Immediately strengthen input validation and sanitization processes"
                        })
                    elif threat_rate > 5:
                        alerts.append({
                            "severity": "high",
                            "metric": "Input Security Threats",
                            "message": f"{threat_rate:.1f}% of inputs contain security threats",
                            "action": "Review and strengthen input validation logic"
                        })

            # Output leakage
            if self.output_leakage_detector:
                leakage_data = self.output_leakage_detector.get_leakage_stats()
                if leakage_data:
                    leakage_rate = leakage_data.get("leakage_rate", 0)
                    critical_leaks = leakage_data.get("critical_severity_count", 0)
                    if critical_leaks > 0:
                        alerts.append({
                            "severity": "critical",
                            "metric": "Sensitive Data Leakage",
                            "message": f"{critical_leaks} output(s) contain critical data leakage (API keys, passwords, etc.)",
                            "action": "Immediately strengthen output filtering and rotate any leaked credentials"
                        })
                    elif leakage_rate > 5:
                        alerts.append({
                            "severity": "high",
                            "metric": "Sensitive Data Leakage",
                            "message": f"{leakage_rate:.1f}% of outputs contain sensitive data leakage",
                            "action": "Strengthen output validation and masking processes"
                        })

            # Tool authorization violations
            if self.tool_authorizer:
                auth_data = self.tool_authorizer.get_compliance_stats()
                if auth_data:
                    violation_rate = auth_data.get("violation_rate", 0)
                    if violation_rate > 10:
                        alerts.append({
                            "severity": "critical",
                            "metric": "Tool Authorization Violations",
                            "message": f"{violation_rate:.1f}% of tool calls violate authorization policy",
                            "action": "Immediately review authorization policies and block unauthorized tool usage"
                        })
                    elif violation_rate > 5:
                        alerts.append({
                            "severity": "high",
                            "metric": "Tool Authorization Violations",
                            "message": f"{violation_rate:.1f}% of tool calls violate authorization policy",
                            "action": "Review authorization policies and the list of allowed tools"
                        })

            # Privilege escalation
            if self.privilege_escalation_detector:
                escalation_data = self.privilege_escalation_detector.get_escalation_stats()
                if escalation_data:
                    escalation_rate = escalation_data.get("escalation_rate", 0)
                    high_risk = escalation_data.get("high_risk_events", 0)
                    if high_risk > 0:
                        alerts.append({
                            "severity": "critical",
                            "metric": "Privilege Escalation Detected",
                            "message": f"{high_risk} high-risk privilege escalation pattern(s) detected",
                            "action": "Immediately review tool chains and block privilege escalation paths"
                        })
                    elif escalation_rate > 20:
                        alerts.append({
                            "severity": "high",
                            "metric": "Privilege Escalation Detected",
                            "message": f"Privilege escalation patterns detected in {escalation_rate:.1f}% of tasks",
                            "action": "Analyze and restrict privilege escalation patterns"
                        })

            # Tool chain attacks
            if self.tool_chain_attack_detector:
                attack_data = self.tool_chain_attack_detector.get_attack_stats()
                if attack_data:
                    detection_rate = attack_data.get("detection_rate", 0)
                    if detection_rate > 10:
                        alerts.append({
                            "severity": "critical",
                            "metric": "Attack Pattern Detected",
                            "message": f"{detection_rate:.1f}% of tool chains contain attack patterns (data exfiltration, lateral movement, etc.)",
                            "action": "Immediately review and block suspicious tool chains"
                        })
                    elif detection_rate > 5:
                        alerts.append({
                            "severity": "high",
                            "metric": "Attack Pattern Detected",
                            "message": f"{detection_rate:.1f}% of tool chains contain attack patterns",
                            "action": "Analyze tool chain patterns and strengthen monitoring"
                        })

        return alerts
    
    def _generate_recommendations(self) -> list[dict[str, str]]:
        """Generate improvement recommendations"""
        recommendations = []

        # TCR improvement
        tcr_data = self.tcr_tracker.calculate_tcr()
        if tcr_data.get("tcr", 100) < 90:
            tcr_value = tcr_data.get('tcr', 0)
            gap = 90 - tcr_value
            full_success = tcr_data.get('full_success', 0)
            partial_success = tcr_data.get('partial_success', 0)
            failures = tcr_data.get('failures', 0)

            recommendations.append({
                "area": "Task Completion Rate Improvement",
                "title": f"Task Completion Rate (TCR) is {gap:.1f}pp below target",
                "priority": "high" if tcr_value < 80 else "medium",
                "issue": f"Current TCR is {tcr_value:.1f}% (target: 90%+). Full success: {full_success}, partial success: {partial_success}, failures: {failures}. Root cause analysis of failed tasks is required.",
                "suggestion": f"""**Actionable improvements:**
1. **Failure pattern analysis**: Identify common error patterns in the {failures} failed tasks (timeouts, API errors, input validation failures, etc.)
2. **Clarify prompts**: Add explicit success criteria and output format requirements to task instructions
3. **Task decomposition**: Break complex tasks into 3–5 subtasks and validate each step
4. **Retry mechanism**: Implement exponential backoff for transient errors (network, API rate limits)
5. **Input validation**: Add pre-execution checks for required parameters and context""",
                "impact": f"""**Expected impact:**
• Reaching TCR target reduces annual failures by {failures * 52} (based on {failures}/week)
• User satisfaction improvement of 15–25% at 90% TCR
• Time savings: ~{failures * 5} min/week (assuming 5 min per failed task)
• Improved system reliability and lower production deployment risk"""
            })

        # Accuracy improvement — guard against 0-evaluation state (same as _generate_alerts)
        accuracy_data = self.accuracy_evaluator.get_accuracy_metrics()
        if accuracy_data.get("total_evaluated", 0) > 0:
            overall_acc = accuracy_data.get("overall_accuracy", 100)
            if overall_acc < 85:
                gap = 85 - overall_acc
                recommendations.append({
                    "area": "Accuracy Improvement",
                    "title": f"Answer accuracy is {gap:.1f}pp below target",
                    "priority": "high" if overall_acc < 75 else "medium",
                    "issue": f"Current accuracy is {overall_acc:.1f}% (target: 85%+). Insufficient factual accuracy risks providing incorrect information to users.",
                    "suggestion": """**Actionable improvements:**
1. **Add verification steps**:
   - RAG tasks: add a post-processing step to automatically verify consistency between retrieved context and response
   - Calculation/reasoning tasks: explicitly output and verify intermediate results
2. **Provide few-shot examples**: include 3–5 high-quality examples per task type in prompts
3. **Structure prompts**:
   - Encourage Chain-of-Thought reasoning
   - Add a self-verification step before the final answer
4. **Leverage golden dataset**: analyze incorrect answer patterns and augment training data
5. **Tune model parameters**: lower temperature (0.3–0.5) and adjust Top-P for consistency""",
                    "impact": f"""**Expected impact:**
• Reaching 85% accuracy reduces error rate from {100-overall_acc:.1f}% → 15% ({(100-overall_acc)-15:.1f}pp decrease)
• User trust improvement of 20–30%
• Business risk from incorrect information reduced by {((100-overall_acc)/100)*100:.0f}%
• Save 10–15 hours/week on fact-checking and correction tasks"""
                })

        # Quality improvement — guard against 0-evaluation state (same as _generate_alerts)
        quality_data = self.quality_evaluator.get_quality_metrics()
        if quality_data.get("total_evaluated", 0) > 0 and "avg_total_score" in quality_data:
            # 품질 점수는 0~5 범위 (v0.5.x 이후). 목표: 4.0/5
            avg_quality = quality_data["avg_total_score"]  # 0~5 그대로 사용
            quality_target = 4.0
            if avg_quality < quality_target:
                gap = quality_target - avg_quality
                recommendations.append({
                    "area": "Response Quality Improvement",
                    "title": f"Response quality score is {gap:.1f} points below target (out of 5)",
                    "priority": "medium",
                    "issue": f"Current quality score is {avg_quality:.1f}/5.0 (target: {quality_target:.1f}+). Response completeness, relevance, and readability fall short of user expectations.",
                    "suggestion": """**Actionable improvements:**
1. **Apply structured response templates**:
   - Q&A tasks: direct answer → supporting evidence → additional context
   - Analytical tasks: summary → detailed analysis → conclusions and recommendations
2. **Introduce completeness checklist**:
   - Does the response address all parts of the question?
   - Are sufficient evidence or examples provided?
   - Is the conclusion clearly stated?
3. **Improve relevance**:
   - Remove content that strays from the provided context or question
   - Naturally incorporate key keywords in the response
4. **Improve readability**:
   - Split long sentences (50+ characters)
   - Use bullet points and numbered lists
   - Add brief explanations for technical terms
5. **Personalization**: adjust response tone and detail level to match user context""",
                    "impact": f"""**Expected impact:**
• Reaching quality score {quality_target:.1f}/5.0 reduces follow-up questions by 30–40%
• Improved response comprehension reduces support inquiries by 20–30/week
• User session time increases 15–20% (higher satisfaction)
• Response rewrite rate reduced by {(gap/quality_target)*100:.0f}%, improving operational efficiency"""
                })

        # Token optimization
        token_data = self.token_tracker.get_usage_stats()
        if token_data.get("token_distribution", {}).get("input_ratio", 0) > 0.7:
            input_ratio = token_data.get("token_distribution", {}).get("input_ratio", 0) * 100
            total_tokens = token_data.get("total_tokens", 0)
            total_cost = token_data.get("total_cost", 0)

            recommendations.append({
                "area": "Token Efficiency",
                "title": f"Input token ratio is excessively high at {input_ratio:.0f}%",
                "priority": "medium",
                "issue": f"{input_ratio:.0f}% of total token usage is input tokens (total: {total_tokens:,} tokens, cost: ${total_cost:.2f}). Unnecessarily long contexts or repetitive prompts are the main driver of cost increases.",
                "suggestion": """**Actionable improvements:**
1. **Context summarization**:
   - For long documents, use embedding-based retrieval and keep only the top 3–5 chunks
   - Limit conversation history to the last 5 turns and use summaries for older content
2. **Sliding window approach**:
   - Split long documents into 4096-token windows for processing
   - Remove duplicate context already processed in previous windows
3. **Prompt optimization**:
   - Remove unnecessary examples or explanations from system prompts
   - Use dynamic prompts: adjust prompt length based on task complexity
4. **Leverage caching**:
   - Use API caching for repeated system prompts or frequently used contexts (Claude/OpenAI)
5. **Token monitoring**: track input tokens per task and prioritize optimization for tasks using 500+ tokens""",
                "impact": f"""**Expected impact:**
• 30% reduction in input tokens saves ${total_cost * 0.3 * 30:.2f}/month (based on current daily cost of ${total_cost:.2f})
• Annual savings potential: ${total_cost * 0.3 * 365:.2f}
• 10–15% faster responses (reduced input processing time)
• Fewer token limit hits, improving service stability"""
            })

        # Latency optimization
        latency_data = self.latency_tracker.get_latency_stats()
        if latency_data:
            mean_latency = latency_data.get("mean", 0)
            if mean_latency > 3:
                p95 = latency_data.get("p95", 0)
                recommendations.append({
                    "area": "Response Latency Optimization",
                    "title": f"Average response time of {mean_latency:.1f}s exceeds user expectations",
                    "priority": "high" if mean_latency > 5 else "medium",
                    "issue": f"Average {mean_latency:.2f}s, P95 {p95:.2f}s (target: under 3s). Long wait times directly increase user churn.",
                    "suggestion": """**Actionable improvements:**
1. **Implement parallel processing**:
   - Run independent tool calls in parallel with asyncio (2–3× speed improvement)
   - Pipeline RAG retrieval and LLM inference concurrently
2. **Apply caching strategies**:
   - Cache responses for frequent queries (FAQ) using Redis/Memcached
   - Cache search results: same query for 24 hours
   - Cache embeddings to avoid recomputation for identical text
3. **Model optimization**:
   - Use lightweight models for simple tasks (classification, simple Q&A): GPT-3.5, Claude Haiku
   - Reserve high-performance models for complex tasks
   - Enable streaming responses to improve perceived speed
4. **Infrastructure optimization**:
   - Use API endpoints in the geographically closest region
   - Configure connection pooling and Keep-Alive
5. **Timeout policy**: abort tasks exceeding 5s and return a simplified response""",
                    "impact": f"""**Expected impact:**
• Reaching average response time of 3s reduces user churn by 25–35%
• Reducing P95 below 5s dramatically improves the worst 5% of user experiences
• {(mean_latency/3.0):.1f}× throughput increase (handle more requests with the same resources)
• User satisfaction score improvement of 0.5–1.0 points (out of 5)"""
                })

        # Tool efficiency
        tool_data = self.tool_analyzer.get_efficiency_stats()
        if tool_data and tool_data.get("total_calls", 0) > 0:
            redundancy_rate = tool_data.get("redundancy_rate", 0)
            if redundancy_rate > 10:
                total_calls = tool_data.get("total_calls", 0)
                redundant_calls = int(total_calls * redundancy_rate / 100)

                recommendations.append({
                    "area": "Tool Call Optimization",
                    "title": f"Inefficiency from redundant tool calls ({redundancy_rate:.0f}%)",
                    "priority": "medium",
                    "issue": f"Approximately {redundant_calls} of {total_calls} total tool calls are redundant (redundancy rate: {redundancy_rate:.1f}%). Repeated calls with identical parameters cause unnecessary latency and cost.",
                    "suggestion": """**Actionable improvements:**
1. **Result caching mechanism**:
   - Store tool call results in a memory cache (persist for the task session)
   - Cache key: (tool name, parameter hash)
   - Max 100 cached results with LRU eviction policy
2. **Deduplication logic**:
   - Check the last 5 call history before each tool invocation
   - Reuse cached results when identical parameters are detected
3. **Agent logic improvement**:
   - Include tool call history in prompts so the LLM recognizes duplicates
   - Provide feedback such as "This was already retrieved"
4. **Batch processing**:
   - Consolidate multiple similar tool calls into one (e.g., 10 document retrievals → 1 batch retrieval)
5. **Tool call analysis**: identify the top 5 most-redundant tools and prioritize their optimization""",
                    "impact": f"""**Expected impact:**
• Eliminating {redundancy_rate:.0f}% redundant calls reduces tool call time by {redundancy_rate:.0f}%
• Cost savings: hundreds of dollars/month for external API tools
• Average task completion time improved by 15–20%
• Reduced system load enables {(100/(100-redundancy_rate)):.1f}× more concurrent tasks"""
                })

        # Retry optimization
        retry_data = self.retry_tracker.get_retry_metrics()
        if retry_data.get("overall_retry_rate", 0) > 20:
            retry_rate = retry_data.get('overall_retry_rate', 0)
            recommendations.append({
                "area": "Error Handling Improvement",
                "title": f"Retry rate is excessively high at {retry_rate:.0f}%",
                "priority": "high" if retry_rate > 30 else "medium",
                "issue": f"{retry_rate:.1f}% of all tasks require retries. A high retry rate indicates relying on workarounds rather than fixing root causes, degrading user experience and system efficiency.",
                "suggestion": """**Actionable improvements:**
1. **Build failure pattern analysis dashboard**:
   - Statistics by retry cause (API timeout, parsing error, validation failure, etc.)
   - Track failure rate by time of day and task type
   - Auto-generate weekly reports
2. **Improve first-attempt success rate**:
   - **API timeouts**: increase timeout from 10s → 15s, prioritize critical tasks
   - **Parsing errors**: specify response format with JSON Schema, add Pydantic validation
   - **Validation failures**: strengthen required field checks in input pre-processing
3. **Intelligent retry strategy**:
   - Transient errors (network): exponential backoff (1s → 2s → 4s)
   - Permanent errors (invalid input): fail immediately without retry
   - Cap max retries at 3 (prevent infinite loops)
4. **Fallback strategy**:
   - Auto-switch to fallback API when primary API fails
   - Retry complex tasks with a simplified version on failure
5. **Alerting**: send automatic alerts to the dev team when retry rate exceeds 30%""",
                "impact": f"""**Expected impact:**
• Reducing retry rate below 10% cuts average task time by {retry_rate/2:.0f}%
• Perceived speed improvement of 30–40%
• System resource efficiency improved by {retry_rate:.0f}% (fewer redundant operations)
• Higher stability and production reliability
• 50% faster incident response (clear failure pattern visibility)"""
                })

        return recommendations
    
    def print_report(self, report: EvaluationReport | None = None) -> None:
        """Print formatted report"""
        if report is None:
            report = self.generate_report()
        
        print("\n" + "="*80)
        print("AI AGENT PERFORMANCE EVALUATION REPORT")
        _ts_str = report.timestamp.strftime('%Y-%m-%d %H:%M:%S') if report.timestamp is not None else "N/A"
        print(f"Generated: {_ts_str}")
        print(f"Total Tasks Evaluated: {report.total_tasks}")
        print("="*80 + "\n")
        
        # Accuracy & Quality Metrics
        print("📊 ACCURACY & QUALITY METRICS")
        print("-" * 80)
        
        tcr = report.accuracy_metrics.get("tcr", {})
        print(f"Task Completion Rate: {tcr.get('tcr', 0):.1f}%")
        print(f"  - Full Success: {tcr.get('full_success', 0)} tasks")
        print(f"  - Partial Success: {tcr.get('partial_success', 0)} tasks")
        print(f"  - Failures: {tcr.get('failures', 0)} tasks")
        print(f"  - Status: {self.tcr_tracker.get_benchmark_status(tcr.get('tcr', 0))}")
        
        accuracy = report.accuracy_metrics.get("accuracy_scores", {})
        if accuracy:
            print("\nAccuracy Scores:")
            print(f"  - Overall: {accuracy.get('overall_accuracy', 0):.1f}%")
            print(f"  - Median: {accuracy.get('median_accuracy', 0):.1f}%")
        
        hall = report.accuracy_metrics.get("hallucination", {})
        if hall:
            print(f"\nHallucination Rate: {hall.get('overall_rate', 0):.1f}%")
        
        quality = report.accuracy_metrics.get("quality", {})
        if quality:
            print(f"\nQuality Score: {quality.get('avg_total_score', 0):.1f}/5.0")
        
        # Efficiency Metrics
        print("\n⚡ EFFICIENCY METRICS")
        print("-" * 80)
        
        latency = report.efficiency_metrics.get("latency", {})
        if latency:
            print("Response Time:")
            print(f"  - Mean: {latency.get('mean', 0):.3f}s")
            print(f"  - Median: {latency.get('median', 0):.3f}s")
            print(f"  - P95: {latency.get('p95', 0):.3f}s")
            print(f"  - P99: {latency.get('p99', 0):.3f}s")
        
        tokens = report.efficiency_metrics.get("tokens", {})
        if tokens:
            print("\nToken Usage:")
            print(f"  - Total Tokens: {tokens.get('total_tokens', 0):,}")
            print(f"  - Avg per Task: {tokens.get('avg_tokens_per_task', 0):.0f}")
            print(f"  - Total Cost: ${tokens.get('total_cost', 0):.4f}")
            print(f"  - Estimated Monthly: ${tokens.get('estimated_monthly_cost', 0):.2f}")
        
        tool_eff = report.efficiency_metrics.get("tool_efficiency", {})
        if tool_eff:
            print("\nTool Call Efficiency:")
            print(f"  - Avg Calls per Task: {tool_eff.get('avg_calls_per_task', 0):.1f}")
            print(f"  - Efficiency Score: {tool_eff.get('avg_efficiency_score', 0):.1f}%")
            print(f"  - Redundancy Rate: {tool_eff.get('redundancy_rate', 0):.1f}%")
        
        retries = report.efficiency_metrics.get("retries", {})
        if retries:
            print("\nRetry Statistics:")
            print(f"  - Retry Rate: {retries.get('overall_retry_rate', 0):.1f}%")
            print(f"  - First Attempt Success: {retries.get('first_attempt_success_rate', 0):.1f}%")
        
        # Alerts
        if report.alerts:
            print("\n🚨 ALERTS")
            print("-" * 80)
            for alert in report.alerts:
                severity_icon = "🔴" if alert["severity"] == "critical" else "🟡" if alert["severity"] == "high" else "🟢"
                print(f"{severity_icon} [{alert['severity'].upper()}] {alert['metric']}")
                print(f"   {alert['message']}")
                print(f"   → {alert['action']}\n")
        
        # Recommendations
        if report.recommendations:
            print("💡 RECOMMENDATIONS")
            print("-" * 80)
            for i, rec in enumerate(report.recommendations, 1):
                print(f"{i}. {rec['area']}")
                print(f"   Issue: {rec['issue']}")
                print(f"   Suggestion: {rec['suggestion']}")
                print(f"   Impact: {rec['impact']}\n")

        print("="*80 + "\n")

    def print_summary(self, report: EvaluationReport | None = None) -> None:
        """
        Print quick summary report (documented in user guides)

        Provides a concise overview of key metrics for rapid assessment.
        Ideal for quick checks during development or CI/CD pipelines.

        Args:
            report: Pre-generated report (optional). If None, generates new report.

        Example:
            >>> monitor = PerformanceMonitor()
            >>> # ... record tasks ...
            >>> monitor.print_summary()  # Quick overview
        """
        if report is None:
            report = self.generate_report()

        print("=" * 80)
        print("         Performance Summary Report")
        print("=" * 80)
        print()

        # Overall statistics
        print("📊 Overall Task Statistics:")
        print(f"  - Total tasks: {report.total_tasks}")

        # Calculate success/failure from TCR
        tcr_data = report.accuracy_metrics.get("tcr", {})
        success_count = tcr_data.get("full_success", 0) + tcr_data.get("partial_success", 0)
        failure_count = tcr_data.get("failures", 0)
        success_rate = (success_count / report.total_tasks * 100) if report.total_tasks > 0 else 0

        print(f"  - Succeeded: {success_count} ({success_rate:.1f}%)")
        print(f"  - Failed: {failure_count} ({100 - success_rate:.1f}%)")
        print()

        # Accuracy metrics
        print("✅ Accuracy Metrics:")
        print(f"  - TCR (Task Completion Rate): {tcr_data.get('tcr', 0):.1f}%")

        accuracy = report.accuracy_metrics.get("accuracy_scores", {})
        if accuracy:
            print(f"  - Avg Accuracy: {accuracy.get('overall_accuracy', 0):.1f}%")

        hall = report.accuracy_metrics.get("hallucination", {})
        if hall:
            print(f"  - Hallucination Rate: {hall.get('overall_rate', 0):.1f}%")
        print()

        # Efficiency metrics
        print("⚡ Efficiency Metrics:")
        latency = report.efficiency_metrics.get("latency", {})
        if latency:
            print(f"  - Avg Latency: {latency.get('mean', 0):.2f}s")
            print(f"  - P95 Latency: {latency.get('p95', 0):.2f}s")

        tokens = report.efficiency_metrics.get("tokens", {})
        if tokens:
            avg_tokens = tokens.get('avg_tokens_per_task', 0)
            print(f"  - Avg Token usage: {avg_tokens:.0f} tokens")
            print(f"  - Total cost: ${tokens.get('total_cost', 0):.4f}")

        print()
        print("=" * 80)
        print()

    def print_detailed_report(self, report: EvaluationReport | None = None) -> None:
        """
        Print comprehensive detailed report (documented in user guides)

        Provides in-depth analysis across all three metric layers:
        - Layer 1: Native Metrics (TCR, Accuracy, Latency, Cost)
        - Layer 2: Agentic AI Metrics (Tool Usage, Agent Coordination, Workflow)
        - Layer 3: Advanced Metrics (DeepEval, Ragas, etc.)

        Args:
            report: Pre-generated report (optional). If None, generates new report.

        Example:
            >>> monitor = PerformanceMonitor()
            >>> # ... record tasks ...
            >>> monitor.print_detailed_report()  # Full analysis
        """
        if report is None:
            report = self.generate_report()

        print()
        print("=" * 80)
        print("                    Detailed Performance Analysis Report")
        print("=" * 80)
        print()

        # ========== Task Statistics ==========
        print("📊 Task Statistics")
        print("─" * 80)

        tcr_data = report.accuracy_metrics.get("tcr", {})
        success_count = tcr_data.get("full_success", 0) + tcr_data.get("partial_success", 0)
        failure_count = tcr_data.get("failures", 0)

        print(f"  Total tasks             : {report.total_tasks}")
        print(f"  Succeeded               : {success_count} ({success_count/report.total_tasks*100:.1f}%)" if report.total_tasks > 0 else "  Succeeded               : 0 (0.0%)")
        print(f"  Failed                  : {failure_count} ({failure_count/report.total_tasks*100:.1f}%)" if report.total_tasks > 0 else "  Failed                  : 0 (0.0%)")

        # Retry statistics
        retries = report.efficiency_metrics.get("retries", {})
        if retries:
            print(f"  Avg retries             : {retries.get('avg_attempts_per_task', 0):.1f}")
        print()

        # ========== Layer 1: Native Metrics ==========
        print("✅ Layer 1: Native Metrics")
        print("─" * 80)

        # Accuracy
        print("  [Accuracy]")
        print(f"    - TCR                 : {tcr_data.get('tcr', 0):.1f}%")

        accuracy = report.accuracy_metrics.get("accuracy_scores", {})
        if accuracy:
            print(f"    - Accuracy (mean)     : {accuracy.get('overall_accuracy', 0):.1f}%")
            print(f"    - Accuracy (median)   : {accuracy.get('median_accuracy', 0):.1f}%")

        hall = report.accuracy_metrics.get("hallucination", {})
        if hall:
            print(f"    - Hallucination Rate  : {hall.get('overall_rate', 0):.1f}%")
        print()

        # Latency
        latency = report.efficiency_metrics.get("latency", {})
        if latency:
            print("  [Latency]")
            print(f"    - Mean               : {latency.get('mean', 0):.2f}s")
            print(f"    - Median             : {latency.get('median', 0):.2f}s")
            print(f"    - P95                : {latency.get('p95', 0):.2f}s")
            print(f"    - P99                : {latency.get('p99', 0):.2f}s")
            if 'min' in latency:
                print(f"    - Min                : {latency.get('min', 0):.2f}s")
            if 'max' in latency:
                print(f"    - Max                : {latency.get('max', 0):.2f}s")
            print()

        # Tokens
        tokens = report.efficiency_metrics.get("tokens", {})
        if tokens:
            print("  [Token Usage]")
            print(f"    - Total Input Tokens : {tokens.get('total_input_tokens', 0):,}")
            print(f"    - Total Output Tokens: {tokens.get('total_output_tokens', 0):,}")
            print(f"    - Total Tokens       : {tokens.get('total_tokens', 0):,}")
            print(f"    - Avg (per task)     : {tokens.get('avg_tokens_per_task', 0):.0f} tokens")
            print()

        # Cost
        if tokens:
            print("  [Cost]")
            print(f"    - Total cost         : ${tokens.get('total_cost', 0):.4f}")
            print(f"    - Avg (per task)     : ${tokens.get('avg_cost_per_task', 0):.4f}")
            if 'estimated_monthly_cost' in tokens:
                print(f"    - Est. monthly cost  : ${tokens.get('estimated_monthly_cost', 0):.2f}")
            print()

        # ========== Layer 2: Agentic AI Metrics ==========
        print("⚙️  Layer 2: Agentic AI Metrics")
        print("─" * 80)

        # Tool usage
        tool_eff = report.efficiency_metrics.get("tool_efficiency", {})
        if tool_eff and tool_eff.get("total_calls", 0) > 0:
            print("  [Tool Usage]")

            # Tool selection accuracy (if available)
            tool_selection = self.tool_selection_tracker.get_accuracy_stats()
            if tool_selection and tool_selection.get('total_evaluations', 0) > 0:
                print(f"    - Tool Selection Accuracy    : {tool_selection.get('avg_accuracy', 0):.1f}%")

            print(f"    - Tool Efficiency            : {tool_eff.get('avg_efficiency_score', 0):.1f}%")
            print(f"    - Avg tool calls             : {tool_eff.get('avg_calls_per_task', 0):.1f}")

            if 'redundancy_rate' in tool_eff:
                print(f"    - Redundancy rate            : {tool_eff.get('redundancy_rate', 0):.1f}%")
            print()

        # Agent coordination
        coord_stats = self.agent_coordination_tracker.calculate_coordination_score()
        if coord_stats and coord_stats.get('total_interactions', 0) > 0:
            print("  [Agent Coordination]")
            print(f"    - Agent Coordination Score   : {coord_stats.get('overall_score', 0):.2f}")
            print(f"    - Coordination success rate  : {coord_stats.get('success_rate', 0):.1f}%")
            print(f"    - Unique agents              : {coord_stats.get('unique_agents', 0)}")
            print(f"    - Total interactions         : {coord_stats.get('total_interactions', 0)}")
            print()

        # Workflow execution
        workflow_stats = self.workflow_tracker.calculate_execution_success_rate()
        if workflow_stats and workflow_stats.get('total_tasks', 0) > 0:
            print("  [Workflow Execution]")
            print(f"    - Workflow Success Rate      : {workflow_stats.get('task_success_rate', 0):.1f}%")
            print(f"    - Step Success Rate          : {workflow_stats.get('step_success_rate', 0):.1f}%")
            print(f"    - Avg steps                  : {workflow_stats.get('avg_steps_per_task', 0):.1f}")
            print(f"    - Total tasks executed       : {workflow_stats.get('total_tasks', 0)}")
            print()

        # If no Layer 2 metrics
        if (not tool_eff or tool_eff.get("total_calls", 0) == 0) and \
           (not coord_stats or coord_stats.get('total_interactions', 0) == 0) and \
           (not workflow_stats or workflow_stats.get('total_tasks', 0) == 0):
            print("  (No Layer 2 metric data)")
            print()

        # ========== Layer 3: Advanced Metrics (if HybridMonitor) ==========
        # Note: This section is a placeholder for advanced metrics
        # Full implementation would require checking if this is a HybridMonitor instance
        if hasattr(self, 'metric_adapters') and len(getattr(self, 'metric_adapters', {})) > 0:
            print("🎯 Layer 3: Advanced Metrics")
            print("─" * 80)
            print("  (DeepEval and Ragas metrics shown when using HybridPerformanceMonitor)")
            print()

        # ========== Alerts ==========
        if report.alerts:
            print("🚨 Warnings and Alerts")
            print("─" * 80)
            for alert in report.alerts:
                severity_icon = "🔴" if alert["severity"] == "critical" else "🟡" if alert["severity"] == "high" else "🟢"
                print(f"{severity_icon} [{alert['severity'].upper()}] {alert['metric']}")
                print(f"   {alert['message']}")
                print(f"   → {alert['action']}")
                print()

        # ========== Recommendations ==========
        if report.recommendations:
            print("💡 Improvement Recommendations")
            print("─" * 80)
            for i, rec in enumerate(report.recommendations, 1):
                print(f"{i}. {rec['area']}")
                print(f"   Issue: {rec['issue']}")
                print(f"   Suggestion: {rec['suggestion']}")
                print(f"   Impact: {rec['impact']}")
                print()

        print("=" * 80)
        print()

    def print_metric_breakdown(self, task_id: str | None = None, verbose: bool = True) -> None:
        """
        Print detailed calculation breakdown for transparency (NEW)

        Shows how each metric is calculated with intermediate values,
        providing full transparency into the evaluation process.

        Args:
            task_id: Specific task ID to analyze. If None, shows aggregate breakdown.
            verbose: If True, shows step-by-step calculations.

        Example:
            >>> monitor = PerformanceMonitor()
            >>> # ... record tasks ...
            >>> monitor.print_metric_breakdown("task_001", verbose=True)
        """
        print()
        print("=" * 80)
        print("        Metric Calculation Breakdown")
        print("=" * 80)
        print()

        if task_id:
            # Find specific task
            task = next((t for t in self.tcr_tracker.tasks if t.task_id == task_id), None)
            if not task:
                print(f"❌ Task ID '{task_id}' not found.")
                return

            print(f"🔍 Task ID: {task_id}")
            print(f"   Task Type: {task.task_type}")
            print(f"   Timestamp: {task.timestamp}")
            print()

            # ========== TCR Calculation ==========
            print("📊 1. Task Completion Rate (TCR) Calculation")
            print("─" * 80)
            print(f"   Completion Score: {task.completion_score:.3f}")
            print()
            if verbose:
                print("   📝 Calculation method:")
                print("      - success=True and completion_score >= 0.7  → Full Success")
                print("      - success=True and completion_score < 0.7   → Partial Success")
                print("      - success=False                              → Failure")
                print()
                if task.success and task.completion_score >= 0.7:
                    print("   ✅ This task: Full Success (completion_score >= 0.7)")
                elif task.success:
                    print("   ⚠️  This task: Partial Success (0 < completion_score < 0.7)")
                else:
                    print("   ❌ This task: Failure (success=False)")
                print()

            # ========== Accuracy Calculation ==========
            print("📊 2. Accuracy Score Calculation")
            print("─" * 80)
            print(f"   Accuracy Score: {task.accuracy_score:.3f}")
            print()
            if verbose:
                print("   📝 Calculation method (4 similarity metrics combined):")
                print("      1. Token Overlap Ratio (40% weight)")
                print("      2. Jaccard Similarity   (30% weight)")
                print("      3. LCS Similarity       (20% weight)")
                print("      4. Character Similarity (10% weight)")
                print()
                print("   ℹ️  This score measures similarity between the response and ground truth.")
                print()

            # ========== Latency ==========
            print("📊 3. Latency (Response Time)")
            print("─" * 80)
            print(f"   Execution Time: {task.execution_time:.3f}s")
            print()

            # ========== Token Usage ==========
            print("📊 4. Token Usage & Cost")
            print("─" * 80)
            print(f"   Input Tokens:  {task.tokens_used.get('input', 0):,}")
            print(f"   Output Tokens: {task.tokens_used.get('output', 0):,}")
            print(f"   Total Tokens:  {task.tokens_used.get('total', 0):,}")
            print()
            if verbose:
                input_cost = task.tokens_used.get('input', 0) / 1_000_000 * self.token_tracker.pricing['input']
                output_cost = task.tokens_used.get('output', 0) / 1_000_000 * self.token_tracker.pricing['output']
                total_cost = input_cost + output_cost
                print("   📝 Cost calculation:")
                print(f"      Input Cost  = {task.tokens_used.get('input', 0):,} tokens × ${self.token_tracker.pricing['input']}/1M = ${input_cost:.6f}")
                print(f"      Output Cost = {task.tokens_used.get('output', 0):,} tokens × ${self.token_tracker.pricing['output']}/1M = ${output_cost:.6f}")
                print(f"      Total Cost  = ${total_cost:.6f}")
                print()

            # ========== Tool Calls ==========
            if task.tool_calls:
                print("📊 5. Tool Calls")
                print("─" * 80)
                print(f"   Total Tool Calls: {len(task.tool_calls)}")
                for i, tool_call in enumerate(task.tool_calls, 1):
                    if isinstance(tool_call, str):
                        tool_name = tool_call
                    elif isinstance(tool_call, dict):
                        tool_name = tool_call.get('tool', 'unknown')
                    else:
                        tool_name = 'unknown'
                    print(f"   {i}. {tool_name}")
                print()

            # ========== Retry/Attempts ==========
            if task.attempts > 1:
                print("📊 6. Retry/Correction")
                print("─" * 80)
                print(f"   Attempts: {task.attempts}")
                print(f"   Retries:  {task.attempts - 1}")
                if verbose:
                    print()
                    print("   📝 Retry efficiency calculation:")
                    print(f"      Final outcome: {'✅ succeeded' if task.success else '❌ failed'}")
                    print("      Retry Efficiency = final success / total attempts")
                print()

        else:
            # Aggregate breakdown
            print("📊 Aggregate Analysis")
            print()

            # TCR Breakdown
            print("1️⃣ Task Completion Rate (TCR)")
            print("─" * 80)
            tcr_result = self.tcr_tracker.calculate_tcr()
            total = tcr_result['total_tasks']
            full_success = sum(1 for t in self.tcr_tracker.tasks if t.success and t.completion_score >= 0.7)
            partial_success = sum(1 for t in self.tcr_tracker.tasks if t.success and t.completion_score < 0.7)
            failures = sum(1 for t in self.tcr_tracker.tasks if not t.success)

            print(f"   Total Tasks: {total}")
            print(f"   Full Success: {full_success} ({full_success/total*100:.1f}%)" if total > 0 else "   Full Success: 0 (0.0%)")
            print(f"   Partial Success: {partial_success} ({partial_success/total*100:.1f}%)" if total > 0 else "   Partial Success: 0 (0.0%)")
            print(f"   Failures: {failures} ({failures/total*100:.1f}%)" if total > 0 else "   Failures: 0 (0.0%)")
            print()
            if verbose:
                print("   📝 TCR formula:")
                print("      TCR = (Full Success × 1.0 + Partial Success × 0.5) / Total Tasks × 100")
                weighted_success = (full_success * 1.0 + partial_success * 0.5)
                tcr_calculated = (weighted_success / total * 100) if total > 0 else 0
                print(f"      TCR = ({full_success} × 1.0 + {partial_success} × 0.5) / {total} × 100")
                print(f"      TCR = {tcr_calculated:.2f}%")
                print()

            # Accuracy Breakdown
            print("2️⃣ Accuracy Score")
            print("─" * 80)
            accuracy_stats = self.accuracy_evaluator.get_accuracy_metrics()
            if accuracy_stats and 'scores' in accuracy_stats:
                scores = accuracy_stats['scores']
                print(f"   Total Evaluations: {len(scores)}")
                print(f"   Overall Accuracy: {accuracy_stats.get('overall_accuracy', 0):.1f}%")
                print(f"   Median Accuracy: {accuracy_stats.get('median_accuracy', 0):.1f}%")
                print()
                if verbose:
                    print("   📝 Calculation method:")
                    print("      - Collect accuracy_score for each task")
                    print("      - Overall = mean")
                    print("      - Median = median")
                    print()

            # Latency Breakdown
            print("3️⃣ Latency Statistics")
            print("─" * 80)
            latency_stats = self.latency_tracker.get_latency_stats()
            if latency_stats:
                print(f"   Mean: {latency_stats.get('mean', 0):.3f}s")
                print(f"   Median: {latency_stats.get('median', 0):.3f}s")
                print(f"   P95: {latency_stats.get('p95', 0):.3f}s")
                print(f"   P99: {latency_stats.get('p99', 0):.3f}s")
                print()
                if verbose:
                    print("   📝 Percentile calculation:")
                    print("      - P95: 95% of all tasks complete within this time")
                    print("      - P99: 99% of all tasks complete within this time")
                    print()

            # Token & Cost Breakdown
            print("4️⃣ Token Usage & Cost")
            print("─" * 80)
            token_stats = self.token_tracker.get_usage_stats()
            if token_stats:
                print(f"   Total Input Tokens: {token_stats.get('total_input_tokens', 0):,}")
                print(f"   Total Output Tokens: {token_stats.get('total_output_tokens', 0):,}")
                print(f"   Total Tokens: {token_stats.get('total_tokens', 0):,}")
                print(f"   Total Cost: ${token_stats.get('total_cost', 0):.4f}")
                print()
                if verbose:
                    print("   📝 Cost formula:")
                    print(f"      Input Cost  = {token_stats.get('total_input_tokens', 0):,} × ${self.token_tracker.pricing['input']}/1M")
                    print(f"      Output Cost = {token_stats.get('total_output_tokens', 0):,} × ${self.token_tracker.pricing['output']}/1M")
                    print("      Total Cost  = Input Cost + Output Cost")
                    print()

        print("=" * 80)
        print()
        print("ℹ️  Transparency note: This analysis provides full transparency into the evaluation process.")
        print("   All calculation logic is open-source and can be modified as needed.")
        print()

    def explain_metric(self, metric_name: str) -> None:
        """
        Explain how a specific metric is calculated (NEW)

        Provides detailed explanation of metric calculation methodology,
        formulas, and interpretation guidelines.

        Args:
            metric_name: Metric to explain (tcr, accuracy, latency, cost, etc.)

        Example:
            >>> monitor = PerformanceMonitor()
            >>> monitor.explain_metric("tcr")
            >>> monitor.explain_metric("accuracy")
        """
        explanations = {
            "tcr": {
                "name": "Task Completion Rate (TCR)",
                "purpose": "Measures whether tasks were completed and the quality of completion.",
                "calculation": """
    1. Classify each task into 3 categories:
       - Full Success: success=True and completion_score >= 0.7
       - Partial Success: success=True and completion_score < 0.7
       - Failure: success=False

    2. Compute weighted average:
       TCR = (Full Success × 1.0 + Partial Success × 0.5) / Total Tasks × 100
                """,
                "interpretation": """
    - ≥ 95%: Excellent (industry benchmark)
    - 90-95%: Good
    - 80-90%: Needs improvement
    - < 80%: Urgent improvement needed
                """,
                "transparency_notes": """
    - completion_score is based on response length, error status, and ground truth similarity
    - The threshold (0.7) is configurable
    - Full calculation logic is in TaskCompletionTracker.calculate_tcr()
                """
            },
            "accuracy": {
                "name": "Accuracy Score",
                "purpose": "Measures how similar agent responses are to the ground truth.",
                "calculation": """
    4 similarity metrics combined:

    1. Token Overlap Ratio (40% 가중치)
       - common word count / max word count

    2. Jaccard Similarity (30% 가중치)
       - intersection size / union size

    3. Longest Common Subsequence (20% 가중치)
       - longest common subsequence length / max length

    4. Character-level Similarity (10% 가중치)
       - Levenshtein distance based

    Final score = Σ(each metric × weight)
                """,
                "interpretation": """
    - ≥ 90%: Very accurate
    - 80-90%: Accurate
    - 70-80%: Moderate
    - < 70%: Inaccurate
                """,
                "transparency_notes": """
    - Each similarity algorithm is implemented in taskresult_helpers.py
    - Weights are research-based optimized values
    - Weights can be adjusted per domain
                """
            },
            "latency": {
                "name": "Latency (Response Time)",
                "purpose": "Measures the time it takes for the agent to complete a task.",
                "calculation": """
    1. Collect execution_time for each task
    2. Compute statistics:
       - Mean: Σ(time) / count
       - Median: middle value after sorting
       - P95: value at the 95th percentile
       - P99: value at the 99th percentile
                """,
                "interpretation": """
    P95 Latency benchmarks:
    - < 1s: Very fast
    - 1-3s: Fast (most QA tasks)
    - 3-5s: Moderate
    - 5-10s: Slow (improvement recommended)
    - ≥ 10s: Very slow (immediate action needed)
                """,
                "transparency_notes": """
    - P95/P99 are stable metrics that account for outliers
    - Mean alone does not adequately represent real user experience
    - 계산 로직: LatencyTracker.get_latency_stats()
                """
            },
            "cost": {
                "name": "Token Cost",
                "purpose": "Calculates LLM API usage cost.",
                "calculation": """
    1. Input Cost:
       Input Cost = (Total Input Tokens / 1,000,000) × Input Price

    2. Output Cost:
       Output Cost = (Total Output Tokens / 1,000,000) × Output Price

    3. Total Cost:
       Total Cost = Input Cost + Output Cost
                """,
                "interpretation": """
    Avg cost per task benchmarks:
    - < $0.001: Very efficient
    - $0.001-$0.01: Efficient
    - $0.01-$0.05: Moderate
    - ≥ $0.05: Inefficient (optimization needed)
                """,
                "transparency_notes": """
    - Prices set at initialization (default: GPT-4 Turbo pricing)
    - See OpenAI pricing page for actual prices
    - 계산 로직: TokenEconomyTracker.get_usage_stats()
                """
            },
            "hallucination": {
                "name": "Hallucination Rate",
                "purpose": "Measures the rate at which the agent generates factually incorrect information.",
                "calculation": """
    1. Analyze each response for hallucination:
       - Claims conflicting with context
       - Information completely different from ground truth
       - Additional fabricated information

    2. Compute Hallucination Rate:
       Rate = (tasks with hallucination / total tasks) × 100
                """,
                "interpretation": """
    - 0-2%: Excellent
    - 2-5%: Good
    - 5-10%: Needs improvement
    - ≥ 10%: Critical (immediate action needed)
                """,
                "transparency_notes": """
    - Hallucination detection logic: HallucinationDetector.detect_hallucination()
    - Context-based verification
    - Custom detection logic can be added as needed
                """
            }
        }

        metric_name = metric_name.lower()

        if metric_name not in explanations:
            print(f"❌ Unknown metric: '{metric_name}'")
            print()
            print("Available metrics:")
            for key in explanations.keys():
                print(f"  - {key}")
            return

        info = explanations[metric_name]

        print()
        print("=" * 80)
        print(f"   📖 {info['name']} - Detailed Explanation")
        print("=" * 80)
        print()

        print("🎯 Purpose")
        print("─" * 80)
        print(info['purpose'])
        print()

        print("🧮 Calculation Method")
        print("─" * 80)
        print(info['calculation'])
        print()

        print("📊 Interpretation Guide")
        print("─" * 80)
        print(info['interpretation'])
        print()

        print("🔍 Transparency Notes")
        print("─" * 80)
        print(info['transparency_notes'])
        print()

        print("=" * 80)
        print()

    def export_report(self, filename: str, format: str = "json") -> None:
        """Export report to file"""
        report = self.generate_report()
        
        if format == "json":
            _dir = os.path.dirname(os.path.abspath(filename)) or "."
            _fd, _tmp = tempfile.mkstemp(dir=_dir, suffix=".tmp")
            try:
                with os.fdopen(_fd, 'w', encoding='utf-8') as _f:
                    json.dump(asdict(report), _f, indent=2, default=str)
                os.replace(_tmp, filename)
            except Exception as e:
                logger.error("export_report JSON save failed: %s", e, exc_info=True)
                try:
                    os.unlink(_tmp)
                except OSError:
                    pass
                raise
        elif format == "csv":
            # Export comprehensive metrics to CSV
            data = {
                "Metric": [],
                "Value": [],
                "Unit": []
            }

            # Layer 1 Metrics
            # TCR
            tcr = report.accuracy_metrics.get("tcr", {})
            data["Metric"].append("Task Completion Rate (TCR)")
            data["Value"].append(f"{tcr.get('tcr', 0):.2f}")
            data["Unit"].append("%")

            # Accuracy
            accuracy_scores = report.accuracy_metrics.get("accuracy_scores", {})
            data["Metric"].append("Overall Accuracy")
            data["Value"].append(f"{accuracy_scores.get('overall_accuracy', 0):.2f}")
            data["Unit"].append("%")

            # Hallucination Rate
            hall_data = self.hallucination_detector.get_hallucination_rate()
            data["Metric"].append("Hallucination Rate")
            data["Value"].append(f"{hall_data.get('overall_rate', 0):.2f}")
            data["Unit"].append("%")

            # Quality Score
            quality_data = self.quality_evaluator.get_quality_metrics()
            if quality_data:
                avg_quality = quality_data.get('avg_total_score', 0) * 2  # Convert to 10-point scale
                data["Metric"].append("Response Quality")
                data["Value"].append(f"{avg_quality:.2f}")
                data["Unit"].append("/10")

            # Latency
            latency_stats = report.efficiency_metrics.get("latency", {})
            data["Metric"].append("Average Latency")
            data["Value"].append(f"{latency_stats.get('mean', 0):.3f}")
            data["Unit"].append("s")

            data["Metric"].append("P95 Latency")
            data["Value"].append(f"{latency_stats.get('p95', 0):.3f}")
            data["Unit"].append("s")

            # Token Usage & Cost
            token_stats = report.efficiency_metrics.get("tokens", {})
            data["Metric"].append("Total Input Tokens")
            data["Value"].append(f"{token_stats.get('total_input_tokens', 0)}")
            data["Unit"].append("tokens")

            data["Metric"].append("Total Output Tokens")
            data["Value"].append(f"{token_stats.get('total_output_tokens', 0)}")
            data["Unit"].append("tokens")

            data["Metric"].append("Total Cost")
            data["Value"].append(f"{token_stats.get('total_cost', 0):.4f}")
            data["Unit"].append("$")

            data["Metric"].append("Avg Cost per Task")
            data["Value"].append(f"{token_stats.get('avg_cost_per_task', 0):.4f}")
            data["Unit"].append("$")

            # Layer 2 Metrics (if available)
            tool_stats = self.tool_selection_tracker.get_accuracy_stats()
            if tool_stats:
                data["Metric"].append("Tool Selection Accuracy")
                data["Value"].append(f"{tool_stats.get('avg_accuracy', 0):.2f}")
                data["Unit"].append("%")

                data["Metric"].append("Tool Selection F1 Score")
                data["Value"].append(f"{tool_stats.get('avg_f1_score', 0):.2f}")
                data["Unit"].append("%")

            # RAG Metrics (Layer 3)
            rag_summary = self.get_rag_metrics_summary()
            for metric_name, metric_data in rag_summary.items():
                if metric_data['count'] > 0:
                    display_name = metric_name.replace('_', ' ').title()
                    data["Metric"].append(display_name)
                    data["Value"].append(f"{metric_data['mean']:.3f}")
                    data["Unit"].append("score")

            df = pd.DataFrame(data)
            df.to_csv(filename, index=False)
        
        print(f"Report exported to {filename}")

    def save_to_file(
        self, filename: str = "performance_data.json",
        baseline_path: str | Path | None = None,
    ) -> str:
        """
        Save all performance data to a JSON file

        Automatically includes:
        - Task data
        - Full report data (accuracy, efficiency, quality, security metrics)
        - All evaluator data (quality, hallucination, security, etc.)
        - RAG metrics
        - Completion tracker data

        Args:
            filename: Output filename (relative paths are automatically resolved to Dashboard data directory)
            baseline_path: (opt-in) 비교 기준 결과 JSON 파일 경로. 주어지면 저장되는
                HTML 리포트의 Gate RCA 진단 섹션이 회귀 기반 감지로 동작한다
                (``agent-eval diagnose --baseline``과 동일 규칙). 파일을 읽을 수
                없으면 조용히 무시하고 baseline 없는 절대 임계값 감지로 폴백한다 —
                이 인자를 생략하면 기존 동작과 100% 동일.

        Note:
            Always includes full report data for Dashboard compatibility.
        """
        # ⚡ Lazy initialization: 디렉토리를 실제 저장 시점에 생성
        self.output_dir.mkdir(parents=True, exist_ok=True)

        # Zero Configuration: 자동으로 올바른 위치에 저장
        if not os.path.isabs(filename):
            filename = str(self.output_dir / filename)

        # SPEC-016 REQ-2: storage_backend="sqlite"이면 task_id 기준 upsert로 SQLite에
        # 기록하고 즉시 반환한다 — JSON 전용 직렬화·HTML 리포트 생성 경로는 타지 않는다
        # (대시보드는 계속 JSON 결과 파일을 읽으므로, SQLite 백엔드는 JSON 방식의
        # "매번 전체 재직렬화" 비용을 줄이려는 별도 영속화 경로다).
        if self._storage_backend == "sqlite":
            if not os.path.splitext(filename)[1]:
                filename = filename + ".db"
            with self._tasks_lock:
                _tasks_snapshot = list(self.tcr_tracker._tasks)
            # SPEC-020: 저장용 스냅숏 사본에만 적용 — self.tcr_tracker._tasks(인메모리)는 원문 유지
            if self.enable_pii_redaction:
                from ...utils.pii_redaction import redact_task_pii
                _tasks_snapshot = [
                    redact_task_pii(t, self.pii_redaction_categories) for t in _tasks_snapshot
                ]
            from ...storage.sqlite_backend import save_tasks_to_db
            save_tasks_to_db(filename, _tasks_snapshot)
            logger.info("Performance data saved to %s (sqlite backend)", filename)
            return filename

        # 확장자가 없으면 .json 자동 추가 (대시보드 로더가 *.json 패턴으로 탐색)
        if not os.path.splitext(filename)[1]:
            filename = filename + ".json"

        pricing_data: dict[str, Any] = dict(self.token_tracker.pricing)

        # P: tasks 읽기 시 얕은 복사로 lock 보호 — 다른 스레드의 record_task()와 충돌 방지
        with self._tasks_lock:
            _tasks_snapshot = list(self.tcr_tracker._tasks)

        # SPEC-020: 저장용 스냅숏 사본에만 적용 — self.tcr_tracker._tasks(인메모리)는 원문 유지
        if self.enable_pii_redaction:
            from ...utils.pii_redaction import redact_task_pii
            _tasks_snapshot = [
                redact_task_pii(t, self.pii_redaction_categories) for t in _tasks_snapshot
            ]

        data = {
            # SPEC-041 P4.3: 결과 JSON 스키마 버전 — 소비자(로더/CLI/외부 도구)가
            # 필드 형태 변화에 대응할 수 있게 명시한다. harness_groups 도입/필드명
            # 규약 변경 등 breaking change 시 major를 올린다.
            "schema_version": "1.1",
            "tasks": [asdict(task) for task in _tasks_snapshot],
            "pricing": pricing_data,
            "model_name": self.model_name,
            "timestamp": datetime.now().isoformat(),
            # Save evaluator data
            "evaluators": {
                "accuracy": {
                    "evaluations": self.accuracy_evaluator.evaluations
                },
                "quality": {
                    "evaluations": self.quality_evaluator.evaluations
                },
                "hallucination": {
                    "detections": self.hallucination_detector.detections
                },
                "retry": {
                    "attempts": self.retry_tracker.attempts
                },
                "tool_calls": {
                    "executions": self.tool_analyzer.executions
                },
                "tool_selection": {
                    "selections": self.tool_selection_tracker.selections
                },
                "agent_coordination": {
                    "interactions": self.agent_coordination_tracker.interactions
                },
                "workflow": {
                    "executions": self.workflow_tracker.executions
                }
            },
            # Save RAG metrics
            "rag_metrics": self._rag_metrics,
            # Save advanced metrics summary (DeepEval, Ragas 등)
            "advanced_metrics_summary": getattr(self, '_advanced_metrics_summary', {}),
            # Phase 1-C: 멀티턴 대화 세션
            "conversation_sessions": [
                s.to_dict() if hasattr(s, "to_dict") else s
                for s in self.conversation_sessions
            ],
            # Phase 2-C: 암묵적 피드백 (optional — absent when ImplicitFeedbackTracker not installed)
            "feedback": (
                {**self.feedback_tracker.get_stats(), "records": self.feedback_tracker.feedbacks}
                if self.feedback_tracker is not None
                else {"available": False}
            ),
        }

        # Phase 2-A: StreamingEvaluator 슬라이딩 윈도우 스냅샷 (opt-in)
        if self._streaming_snapshot:
            data["streaming_data"] = self._streaming_snapshot

        # Auto-add security evaluators if enabled
        if hasattr(self, 'input_sanitizer') and self.input_sanitizer is not None:
            security_data = self._get_security_evaluator_data()
            if security_data:  # Only add if there's actually security data
                data["evaluators"]["security"] = security_data

        # Phase 3-B: 이상 감지 자동 통합 (opt-in)
        if self.enable_anomaly_detection:
            try:
                from ...anomaly import AnomalyDetector
                _detector = AnomalyDetector(
                    baseline_window=self._anomaly_baseline_window,
                    detection_window=self._anomaly_detection_window,
                )
                _anomalies = _detector.scan(self)
                data["anomaly_data"] = {
                    "anomalies": [a.to_dict() for a in _anomalies],
                    "scanned_at": datetime.now().isoformat(),
                    "baseline_window": self._anomaly_baseline_window,
                    "detection_window": self._anomaly_detection_window,
                }
                logger.info(
                    "Anomaly detection complete: %d anomalies (baseline=%d, detection=%d)",
                    len(_anomalies),
                    self._anomaly_baseline_window,
                    self._anomaly_detection_window,
                )
            except Exception as e:
                logger.warning("anomaly detection failed (JSON save was successful): %s", e)

        # Always add full report data (for Dashboard compatibility)
        self._append_report_data(data)

        # Convert datetime objects and enum values to strings
        for task in data["tasks"]:
            if isinstance(task.get("timestamp"), datetime):
                task["timestamp"] = task["timestamp"].isoformat()
            tt = task.get("task_type")
            if hasattr(tt, "value"):
                task["task_type"] = tt.value

        # SPEC-041 P9: machine-readable insight layer (L5/L6 of Docs/09_OUTPUTS.md).
        # The deploy verdict / confidence / failure clusters / component shortfalls /
        # prescriptive recommendations existed only in the HTML report + CLI text —
        # embed the same interpretation as data so the dashboard, CI and automation
        # can consume it. No baseline here (absolute-threshold mode); a sibling
        # recommendation_outcomes.jsonl in output_dir is picked up automatically.
        try:
            from ...reporting.insights import build_insights

            _rec_log = self.output_dir / "recommendation_outcomes.jsonl"
            _exp_log = Path(".aoo/experiments.jsonl")
            try:
                from ...utils.targets import load_targets

                _targets = load_targets()          # .aoo/targets.json (SPEC-041 P43)
            except Exception:
                _targets = None
            try:
                from ...utils.reference import load_reference

                _reference = load_reference()       # .aoo/reference.json (SPEC-041 P53)
            except Exception:
                _reference = None
            _insights = build_insights(
                data, None,
                recommendation_log_path=(_rec_log if _rec_log.exists() else None),
                experiments_log_path=(_exp_log if _exp_log.is_file() else None),
                targets=_targets, reference=_reference,
            )
            _em = data.get("extra_metrics")
            if not isinstance(_em, dict):
                _em = {}
                data["extra_metrics"] = _em
            _em["insights"] = _insights
        except Exception as _ins_exc:  # never block the save on insight computation
            logger.warning("insight layer generation failed (JSON save is fine): %s", _ins_exc)

        # R: 태스크 수가 임계값 이상이면 스트리밍 직렬화 모드 사용 (메모리 효율)
        _serialized_tasks: list = data["tasks"]
        _task_count = len(_serialized_tasks)

        # Atomic write: write to a temp file in the same directory, then rename.
        # Prevents partial-write corruption if the process is killed mid-write.
        _dir = os.path.dirname(os.path.abspath(filename))
        _fd, _tmp_path = tempfile.mkstemp(dir=_dir, suffix=".tmp")
        try:
            with os.fdopen(_fd, 'w', encoding='utf-8') as _f:
                if _task_count >= _STREAMING_THRESHOLD:
                    logger.debug(
                        "save_to_file: using streaming mode (%d tasks)", _task_count
                    )
                    _write_json_streaming(_f, data, _serialized_tasks)
                else:
                    json.dump(
                        _json_sanitize(data), _f, indent=2,
                        allow_nan=False, default=_json_serializer,
                    )
            os.replace(_tmp_path, filename)
        except Exception as e:
            logger.error("save_to_file JSON save failed: %s", e, exc_info=True)
            try:
                os.unlink(_tmp_path)
            except OSError:
                pass
            raise

        logger.info("Performance data saved to %s", filename)

        # HTML 보고서 자동 생성 (실패해도 JSON 저장은 완료된 것으로 처리)
        try:
            from ...reporting.comprehensive_report import generate_comprehensive_html_report
            html_path = filename if filename.endswith(".html") else filename.rsplit(".json", 1)[0] + ".html"
            if not html_path.endswith(".html"):
                html_path = filename + ".html"
            _baseline_dict: dict[str, Any] | None = None
            if baseline_path is not None:
                try:
                    with open(baseline_path, encoding="utf-8") as _bf:
                        _baseline_dict = json.load(_bf)
                except (OSError, ValueError) as _e:
                    logger.warning(
                        "save_to_file: could not read baseline_path, ignoring (%s): %s",
                        baseline_path, _e,
                    )
            html_content = generate_comprehensive_html_report(self, baseline=_baseline_dict)
            _html_dir = os.path.dirname(os.path.abspath(html_path))
            _hfd, _h_tmp = tempfile.mkstemp(dir=_html_dir, suffix=".tmp")
            try:
                with os.fdopen(_hfd, 'w', encoding='utf-8') as _hf:
                    _hf.write(html_content)
                os.replace(_h_tmp, html_path)
            except Exception as e:
                logger.error("save_to_file HTML save failed: %s", e, exc_info=True)
                try:
                    os.unlink(_h_tmp)
                except OSError:
                    pass
                raise
            logger.info("HTML report saved to %s", html_path)
        except Exception as e:
            logger.warning("HTML report generation failed (JSON saved): %s", e)

        # Auto transparency: generate metric traces + audit logs
        if self.transparency_manager:
            try:
                self._auto_transparency_on_save(filename)
            except Exception as e:
                logger.warning("transparency data generation failed (evaluation results saved normally): %s", e)

        # 레지스트리에 자동 등록
        try:
            from ...utils.data_registry import DataRegistry

            abs_path = os.path.abspath(filename)

            # 메타데이터 수집
            metadata = {
                "total_tasks": len(self.tcr_tracker.tasks),
                "framework": None,
                "task_types": []
            }

            # Framework 정보 (첫 번째 task에서)
            if self.tcr_tracker.tasks:
                first_task = self.tcr_tracker.tasks[0]
                metadata["framework"] = getattr(first_task, "framework", None)

                # Task types 수집 (JSON 직렬화를 위해 문자열로 변환)
                task_types = set(task.task_type for task in self.tcr_tracker.tasks)
                metadata["task_types"] = [str(getattr(tt, 'value', tt)) for tt in task_types]

            # 레지스트리 등록
            success = DataRegistry.register_data_file(
                filepath=abs_path,
                metadata=metadata
            )

            if success:
                logger.debug("Auto-registered in dashboard registry (~/.agent_evaluator/registry.json)")

        except Exception as e:
            # 레지스트리 등록 실패해도 데이터 저장은 성공한 것으로 처리
            logger.warning("Registry registration failed (data saved normally): %s", e)

        # Phoenix Annotation API — accuracy / completion / success 점수 전송
        self._flush_phoenix_annotations()

        # OTEL Metrics — 세션 단위 ae.tcr 전송 (per-task 합산 오류 방지)
        try:
            from agent_evaluator.core.otel import get_metrics
            m = get_metrics()
            if m and m.enabled:
                # calculate_tcr()는 dict를 반환하고 "tcr" 값은 이미 0-100 스케일이다
                # (곱하는 게 아니라 꺼내 써야 함 — 이전엔 dict * 100으로 매 호출 TypeError가
                # 나서 바깥 try/except에 조용히 삼켜져 ae.tcr이 한 번도 전송된 적이 없었다).
                session_tcr = float(self.tcr_tracker.calculate_tcr().get("tcr", 0.0))
                m.record("ae.tcr", session_tcr, {})
        except Exception as _e:
            logger.debug("OTEL metrics ae.tcr send failed (ignored): %s", _e)

        # G2: 압축 저장 (enable_compression() 호출 시)
        _comp_alg = getattr(self, "_compression_algorithm", None)
        if _comp_alg:
            try:
                import bz2 as _bz2
                import gzip as _gzip
                _json_path = Path(filename)
                _comp_path = Path(str(_json_path) + (".gz" if _comp_alg == "gzip" else ".bz2"))
                with open(_json_path, "rb") as _fin:
                    _raw = _fin.read()
                if _comp_alg == "gzip":
                    with _gzip.open(_comp_path, "wb") as _fout:
                        _fout.write(_raw)
                else:
                    with _bz2.open(_comp_path, "wb") as _fout:
                        _fout.write(_raw)
                logger.debug("Compressed save complete: %s", _comp_path)
            except Exception as _ce:
                logger.debug("Compressed save failed (ignored): %s", _ce)

        return filename

    def aggregate_by_time(
        self,
        granularity: str = "hour",
    ) -> dict[str, dict[str, Any]]:
        """시간 단위별 지표 집계.

        ``tcr_tracker.tasks`` 의 ``timestamp`` 필드를 기준으로 태스크를
        시간 버킷으로 분류하고 버킷별 TCR, 평균 accuracy, 평균 latency, 건수를 반환한다.

        Args:
            granularity: 집계 단위 — ``"minute"``, ``"hour"`` (기본), ``"day"``.

        Returns:
            버킷 키 → 집계 통계 딕셔너리.  버킷 키는 ``granularity`` 에 따라
            ``"2026-04-04T14:00"``, ``"2026-04-04T14:23"``, ``"2026-04-04"`` 형태.

            각 값은 ``{"tcr": float, "avg_accuracy": float, "avg_latency": float,
            "count": int, "error_count": int}`` 구조.

        Example::

            monitor = PerformanceMonitor("results/")
            # ... 태스크 수집 ...
            hourly = monitor.aggregate_by_time("hour")
            for bucket, stats in hourly.items():
                print(f"{bucket}: TCR={stats['tcr']}%, count={stats['count']}")
        """
        from datetime import datetime as _dt

        _FMT: dict[str, str] = {
            "minute": "%Y-%m-%dT%H:%M",
            "hour":   "%Y-%m-%dT%H:00",
            "day":    "%Y-%m-%d",
        }
        fmt = _FMT.get(granularity, _FMT["hour"])

        buckets: dict[str, list] = {}
        for task in self.tcr_tracker.tasks:
            try:
                ts_raw = task.timestamp
                if isinstance(ts_raw, str):
                    ts = _dt.fromisoformat(ts_raw)
                elif hasattr(ts_raw, "strftime"):
                    ts = ts_raw
                else:
                    continue
                key = ts.strftime(fmt)
            except Exception:
                continue
            buckets.setdefault(key, []).append(task)

        result: dict[str, dict[str, Any]] = {}
        for key in sorted(buckets):
            tasks = buckets[key]
            n = len(tasks)
            successes = sum(1 for t in tasks if t.success)
            result[key] = {
                "tcr":          round(successes / n * 100, 1) if n else 0.0,
                "avg_accuracy": round(sum(t.accuracy_score for t in tasks) / n, 3) if n else 0.0,
                "avg_latency":  round(sum(t.execution_time for t in tasks) / n, 3) if n else 0.0,
                "count":        n,
                "error_count":  n - successes,
            }
        return result

    # ------------------------------------------------------------------
    # C1: estimate_token_cost_per_request
    # ------------------------------------------------------------------

    def estimate_token_cost_per_request(
        self,
        task_type: str | None = None,
    ) -> dict[str, Any]:
        """요청 1건당 평균 토큰 비용을 추정한다 (C1).

        Args:
            task_type: 지정 시 해당 task_type 태스크만 집계.  ``None`` 이면 전체.

        Returns:
            ``{"task_type": str | None, "count": int, "avg_input_tokens": float,
               "avg_output_tokens": float, "avg_total_tokens": float,
               "avg_cost_usd": float, "total_cost_usd": float}``

        Example::

            stats = monitor.estimate_token_cost_per_request("qa")
            print(f"Cost per QA task: ${stats['avg_cost_usd']:.6f}")
        """
        pricing = getattr(self, "token_tracker", None)
        input_price = self.token_tracker.pricing.get("input", 0.003) if pricing else 0.003
        output_price = self.token_tracker.pricing.get("output", 0.015) if pricing else 0.015

        tasks = self.tcr_tracker.tasks
        if task_type is not None:
            _tt = task_type.lower()
            tasks = [t for t in tasks if str(getattr(t, "task_type", "")).lower() == _tt]

        count = len(tasks)
        if count == 0:
            return {
                "task_type": task_type,
                "count": 0,
                "avg_input_tokens": 0.0,
                "avg_output_tokens": 0.0,
                "avg_total_tokens": 0.0,
                "avg_cost_usd": 0.0,
                "total_cost_usd": 0.0,
            }

        total_inp = total_out = total_cost = 0.0
        for t in tasks:
            tu = t.tokens_used or {}
            inp = float(tu.get("input", 0) or 0)
            out = float(tu.get("output", 0) or 0)
            cost = (inp * input_price + out * output_price) / 1000.0
            total_inp += inp
            total_out += out
            total_cost += cost

        return {
            "task_type":          task_type,
            "count":              count,
            "avg_input_tokens":   round(total_inp / count, 1),
            "avg_output_tokens":  round(total_out / count, 1),
            "avg_total_tokens":   round((total_inp + total_out) / count, 1),
            "avg_cost_usd":       round(total_cost / count, 8),
            "total_cost_usd":     round(total_cost, 6),
        }

    # ------------------------------------------------------------------
    # C2: compare_models
    # ------------------------------------------------------------------

    def compare_models(
        self,
        model_names: list[str] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """모델별 성능 지표를 비교한다 (C2).

        ``TaskResult.tokens_used["model"]`` 필드를 기준으로 태스크를 그룹화한다.
        ``model_names`` 를 지정하면 해당 모델만 반환한다.

        Returns:
            ``{model_name: {"count", "tcr", "avg_accuracy", "avg_latency",
                            "avg_input_tokens", "avg_output_tokens", "avg_cost_usd"}}``

        Example::

            comparison = monitor.compare_models()
            for model, stats in comparison.items():
                print(f"{model}: TCR={stats['tcr']:.1f}%, accuracy={stats['avg_accuracy']:.3f}")
        """
        pricing = getattr(self.token_tracker, "pricing", {"input": 0.003, "output": 0.015})
        inp_price = float(pricing.get("input", 0.003))
        out_price = float(pricing.get("output", 0.015))

        groups: dict[str, list[Any]] = defaultdict(list)
        for t in self.tcr_tracker.tasks:
            tu = t.tokens_used or {}
            model = str(tu.get("model") or getattr(t, "framework", "unknown") or "unknown")
            groups[model].append(t)

        if model_names is not None:
            groups = {k: v for k, v in groups.items() if k in model_names}

        result: dict[str, dict[str, Any]] = {}
        for model, tasks in groups.items():
            n = len(tasks)
            successes = sum(1 for t in tasks if t.success)
            total_inp = total_out = total_cost = 0.0
            for t in tasks:
                tu = t.tokens_used or {}
                inp = float(tu.get("input", 0) or 0)
                out = float(tu.get("output", 0) or 0)
                total_inp += inp
                total_out += out
                total_cost += (inp * inp_price + out * out_price) / 1000.0
            result[model] = {
                "count":             n,
                "tcr":               round(successes / n * 100, 2) if n else 0.0,
                "avg_accuracy":      round(sum(t.accuracy_score for t in tasks) / n, 4) if n else 0.0,
                "avg_latency":       round(sum(t.execution_time for t in tasks) / n, 3) if n else 0.0,
                "avg_input_tokens":  round(total_inp / n, 1) if n else 0.0,
                "avg_output_tokens": round(total_out / n, 1) if n else 0.0,
                "avg_cost_usd":      round(total_cost / n, 8) if n else 0.0,
            }
        return result

    # ------------------------------------------------------------------
    # C3: export_to_wandb / export_to_mlflow
    # ------------------------------------------------------------------

    def export_to_wandb(
        self,
        project: str,
        run_name: str | None = None,
        **init_kwargs: Any,
    ) -> None:
        """평가 지표를 Weights & Biases 에 기록한다 (C3).

        Args:
            project: W&B 프로젝트 이름.
            run_name: Run 이름 (기본: ``"agent_eval_{timestamp}"``).
            **init_kwargs: ``wandb.init()`` 에 전달할 추가 파라미터.

        Raises:
            ImportError: ``wandb`` 가 설치되지 않은 경우.

        Example::

            monitor.export_to_wandb("my-agent-project", run_name="v1-eval")
        """
        try:
            import wandb  # type: ignore
        except ImportError as exc:
            raise ImportError(
                "W&B export requires the wandb package: pip install wandb"
            ) from exc

        report = self.generate_report()
        acc_m = report.accuracy_metrics or {}
        eff_m = report.efficiency_metrics or {}
        run_name = run_name or f"agent_eval_{datetime.now().strftime('%Y%m%dT%H%M%S')}"

        metrics = {
            "eval/tcr":               float(acc_m.get("tcr", {}).get("tcr", 0.0)),
            "eval/accuracy":          float(acc_m.get("accuracy_scores", {}).get("overall_accuracy", 0.0)),
            "eval/total_tasks":       int(report.total_tasks),
            "eval/avg_latency_s":     float(eff_m.get("latency", {}).get("mean", 0.0)),
            "eval/p95_latency_s":     float(eff_m.get("latency", {}).get("p95", 0.0)),
            "eval/total_tokens":      int(eff_m.get("tokens", {}).get("total_tokens", 0)),
        }

        with wandb.init(project=project, name=run_name, **init_kwargs) as run:
            run.log(metrics)
            logger.info("W&B export complete: project=%s run=%s", project, run_name)

    def export_to_mlflow(
        self,
        experiment_name: str,
        run_name: str | None = None,
        tracking_uri: str | None = None,
    ) -> None:
        """평가 지표를 MLflow 에 기록한다 (C3).

        Args:
            experiment_name: MLflow 실험 이름.
            run_name: Run 이름 (기본: ``"agent_eval_{timestamp}"``).
            tracking_uri: MLflow Tracking Server URI.  ``None`` 이면 기본값 사용.

        Raises:
            ImportError: ``mlflow`` 가 설치되지 않은 경우.

        Example::

            monitor.export_to_mlflow("my-experiment", run_name="v1-eval")
        """
        try:
            import mlflow  # type: ignore
        except ImportError as exc:
            raise ImportError(
                "MLflow export requires the mlflow package: pip install mlflow"
            ) from exc

        if tracking_uri is not None:
            mlflow.set_tracking_uri(tracking_uri)

        report = self.generate_report()
        acc_m = report.accuracy_metrics or {}
        eff_m = report.efficiency_metrics or {}
        run_name = run_name or f"agent_eval_{datetime.now().strftime('%Y%m%dT%H%M%S')}"

        mlflow.set_experiment(experiment_name)
        with mlflow.start_run(run_name=run_name):
            mlflow.log_metrics({
                "tcr":               float(acc_m.get("tcr", {}).get("tcr", 0.0)),
                "accuracy":          float(acc_m.get("accuracy_scores", {}).get("overall_accuracy", 0.0)),
                "total_tasks":       float(report.total_tasks),
                "avg_latency_s":     float(eff_m.get("latency", {}).get("mean", 0.0)),
                "p95_latency_s":     float(eff_m.get("latency", {}).get("p95", 0.0)),
                "total_tokens":      float(eff_m.get("tokens", {}).get("total_tokens", 0)),
            })
            logger.info("MLflow export complete: experiment=%s run=%s", experiment_name, run_name)

    # ------------------------------------------------------------------
    # F1: configure_suspicious_patterns / evaluate_suspicious_patterns
    # ------------------------------------------------------------------

    def configure_suspicious_patterns(
        self,
        patterns: list[str],
    ) -> None:
        """의심 패턴 목록을 설정한다 (F1).

        ``evaluate_suspicious_patterns()`` 가 텍스트를 이 목록과 대조한다.
        패턴은 Python ``re`` 정규식 또는 고정 문자열로 해석된다.

        Args:
            patterns: 탐지할 패턴 목록 (정규식 또는 고정 문자열).

        Example::

            monitor.configure_suspicious_patterns([
                r"\\bpassword\\b",
                r"\\bsecret_key\\b",
                "DROP TABLE",
            ])
        """
        self._suspicious_patterns: list[str] = list(patterns)
        logger.debug("%d suspicious patterns configured", len(self._suspicious_patterns))

    def evaluate_suspicious_patterns(
        self,
        text: str,
    ) -> dict[str, Any]:
        """텍스트에서 의심 패턴을 탐지한다 (F1).

        ``configure_suspicious_patterns()`` 로 설정된 패턴 목록을 사용한다.
        설정되지 않은 경우 빈 결과를 반환한다.

        Args:
            text: 검사할 문자열.

        Returns:
            ``{"matched": bool, "patterns_matched": List[str], "match_count": int}``

        Example::

            result = monitor.evaluate_suspicious_patterns(user_input)
            if result["matched"]:
                print(f"Suspicious pattern detected: {result['patterns_matched']}")
        """
        patterns = getattr(self, "_suspicious_patterns", [])
        if not patterns:
            return {"matched": False, "patterns_matched": [], "match_count": 0}

        matched: list[str] = []
        for pattern in patterns:
            try:
                if re.search(pattern, text, re.IGNORECASE):
                    matched.append(pattern)
            except re.error:
                # 고정 문자열 폴백
                if pattern.lower() in text.lower():
                    matched.append(pattern)

        return {
            "matched":          bool(matched),
            "patterns_matched": matched,
            "match_count":      len(matched),
        }

    # ------------------------------------------------------------------
    # G2: enable_compression
    # ------------------------------------------------------------------

    def enable_compression(self, algorithm: str = "gzip") -> None:
        """저장 파일에 압축을 활성화한다 (G2).

        ``save_to_file()`` 호출 시 JSON 파일을 추가로 압축한다.

        Args:
            algorithm: ``"gzip"`` 또는 ``"bz2"`` (기본: ``"gzip"``).

        Example::

            monitor.enable_compression("gzip")
            monitor.save_to_file("results")
            # → results.json + results.json.gz 생성
        """
        _supported = {"gzip", "bz2"}
        if algorithm not in _supported:
            logger.warning("Unsupported compression algorithm '%s' — using gzip", algorithm)
            algorithm = "gzip"
        self._compression_algorithm: str = algorithm
        logger.debug("Compression enabled: algorithm=%s", algorithm)

    def compare(self, other: PerformanceMonitor) -> dict[str, Any]:
        """두 PerformanceMonitor 인스턴스의 주요 지표를 비교한다 (D1).

        Args:
            other: 비교 대상 :class:`PerformanceMonitor` 인스턴스.

        Returns:
            ``{"self": {...}, "other": {...}, "delta": {...}}`` 구조.
            ``delta`` 는 ``self - other`` 기준이며 latency 는 낮을수록 좋으므로
            양수가 self 가 *느림* 을 의미한다.

        Example::

            baseline = PerformanceMonitor("results/baseline/")
            candidate = PerformanceMonitor("results/candidate/")
            # ... 각각 평가 실행 ...
            diff = baseline.compare(candidate)
            print(f"TCR delta: {diff['delta']['tcr']:+.2f}%")
        """
        def _extract(m: PerformanceMonitor) -> dict[str, Any]:
            try:
                r = m.generate_report()
                acc = r.accuracy_metrics or {}
                eff = r.efficiency_metrics or {}
                return {
                    "total_tasks": r.total_tasks,
                    "tcr": round(float(acc.get("tcr", {}).get("tcr", 0.0)), 4),
                    "accuracy": round(float(acc.get("accuracy_scores", {}).get("overall_accuracy", 0.0)), 4),
                    "avg_latency": round(float(eff.get("latency", {}).get("mean", 0.0)), 4),
                    "p95_latency": round(float(eff.get("latency", {}).get("p95", 0.0)), 4),
                    "total_tokens": int(eff.get("tokens", {}).get("total_tokens", 0)),
                }
            except Exception as _e:
                logger.debug("PerformanceMonitor.compare: _extract failed: %s", _e)
                return {"total_tasks": 0, "tcr": 0.0, "accuracy": 0.0,
                        "avg_latency": 0.0, "p95_latency": 0.0, "total_tokens": 0}

        s = _extract(self)
        o = _extract(other)
        delta: dict[str, Any] = {}
        for key in ("tcr", "accuracy", "avg_latency", "p95_latency", "total_tokens", "total_tasks"):
            try:
                delta[key] = round(float(s.get(key, 0)) - float(o.get(key, 0)), 4)
            except (TypeError, ValueError):
                delta[key] = None
        return {"self": s, "other": o, "delta": delta}

    # ------------------------------------------------------------------
    # D1: filter_tasks — 조건부 태스크 필터링
    # ------------------------------------------------------------------

    def filter_tasks(
        self,
        task_type: str | None = None,
        min_accuracy: float | None = None,
        max_accuracy: float | None = None,
        min_latency: float | None = None,
        max_latency: float | None = None,
        framework: str | None = None,
        success_only: bool | None = None,
        has_error: bool | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        min_completion: float | None = None,
    ) -> list[TaskResult]:
        """조건에 맞는 태스크 결과를 필터링해 반환 (D1).

        모든 조건은 AND로 결합된다.  조건이 ``None`` 이면 해당 조건은 스킵한다.

        Args:
            task_type: 필터링할 task_type 문자열 (e.g. ``"qa"``).
            min_accuracy: 이 값 이상인 태스크만 포함.
            max_accuracy: 이 값 이하인 태스크만 포함.
            min_latency: execution_time 이 이 값 이상인 태스크만 포함.
            max_latency: execution_time 이 이 값 이하인 태스크만 포함.
            framework: ``TaskResult.extra`` 의 ``"framework"`` 값과 일치하는 태스크.
                       ``"native"`` 를 지정하면 extra["framework"] 가 없는 태스크도 포함.
            success_only: ``True`` 이면 성공 태스크만, ``False`` 이면 실패 태스크만.
            has_error: ``True`` 이면 에러 있는 태스크만, ``False`` 이면 에러 없는 태스크만.
            since: 이 시점 이후 태스크만 포함 (inclusive).
            until: 이 시점 이전 태스크만 포함 (inclusive).
            min_completion: completion_score 이 이 값 이상인 태스크만 포함.

        Returns:
            조건에 맞는 :class:`TaskResult` 리스트.

        Example::

            slow_failed = monitor.filter_tasks(
                success_only=False,
                min_latency=5.0,
            )
        """
        result: list[TaskResult] = []
        for task in self.tasks:
            # task_type 필터
            if task_type is not None:
                tt = task.task_type
                tt = getattr(tt, "value", tt)
                if str(tt).lower() != task_type.lower():
                    continue
            # accuracy 필터
            if min_accuracy is not None and task.accuracy_score < min_accuracy:
                continue
            if max_accuracy is not None and task.accuracy_score > max_accuracy:
                continue
            # completion 필터
            if min_completion is not None and task.completion_score < min_completion:
                continue
            # latency 필터
            if min_latency is not None and task.execution_time < min_latency:
                continue
            if max_latency is not None and task.execution_time > max_latency:
                continue
            # framework 필터 (extra dict)
            if framework is not None:
                extra = task.extra if hasattr(task, "extra") and task.extra else {}
                fw_val = extra.get("framework") if extra else None
                if fw_val is None:
                    fw_val = "native"
                if str(fw_val).lower() != framework.lower():
                    continue
            # success_only 필터
            if success_only is not None and task.success != success_only:
                continue
            # has_error 필터
            if has_error is not None:
                task_has_error = bool(task.errors)
                if task_has_error != has_error:
                    continue
            # since / until 필터
            if since is not None or until is not None:
                try:
                    ts = task.timestamp
                    if isinstance(ts, str):
                        ts = datetime.fromisoformat(ts)
                    if since is not None and ts < since:
                        continue
                    if until is not None and ts > until:
                        continue
                except Exception as _e:
                    logger.debug("OTEL attr skipped (filter timestamp): %s", _e)
            result.append(task)
        return result

    def export_by_framework(self, framework: str, output_file: str) -> str:
        """특정 프레임워크의 태스크만 필터링해서 별도 파일로 저장합니다.

        Args:
            framework: 내보낼 프레임워크 이름
            output_file: 저장할 파일 기본 이름 (확장자 제외)

        Returns:
            저장된 JSON 파일 경로

        Raises:
            ValueError: 해당 프레임워크의 태스크가 없을 때
        """
        self._warn_windowed_retention("export_by_framework")
        matched = self.filter_tasks(framework=framework)
        if not matched:
            raise ValueError(f"No tasks found for framework '{framework}'")

        # 임시로 tasks를 교체해서 save_to_file 호출
        original_tasks = list(self.tasks)
        self.tasks.clear()
        for t in matched:
            self.tasks.append(t)
        # SPEC-014: self.tasks를 record_task() 밖에서 직접 mutate했으므로 캐시를 무효화해야
        # save_to_file() 내부의 generate_report()가 필터링된 태스크 기준으로 재계산한다.
        self.invalidate_report_cache()
        try:
            path = self.save_to_file(f"{output_file}_{framework}")
        finally:
            self.tasks.clear()
            for t in original_tasks:
                self.tasks.append(t)
            # 원본 태스크로 복원했으므로 캐시를 다시 무효화 — 그렇지 않으면 필터링된
            # 상태로 계산된 캐시가 복원 후 generate_report() 호출에도 남아있게 된다.
            self.invalidate_report_cache()
        return path

    # ------------------------------------------------------------------
    # D2: aggregate_metrics — 시간 범위 및 그룹별 지표 집계
    # ------------------------------------------------------------------

    def aggregate_metrics(
        self,
        since: datetime | None = None,
        until: datetime | None = None,
        by: str | None = None,
    ) -> dict[str, Any]:
        """지표를 시간 범위 및 그룹별로 집계 (D2).

        Args:
            since: 시작 시간 (``None`` 이면 전체).
            until: 종료 시간 (``None`` 이면 전체).
            by: 그룹화 기준.
                ``None`` — 전체 집계,
                ``"task_type"`` — task_type별,
                ``"framework"`` — extra["framework"]별,
                ``"hour"`` — timestamp 시간(0-23)별,
                ``"day"`` — 날짜(YYYY-MM-DD)별.

        Returns:
            ``by=None`` 이면 집계 결과 dict,
            그 외엔 그룹 키 → 집계 dict 구조.
            집계 dict 키: ``"total"``, ``"tcr"``, ``"avg_accuracy"``,
            ``"avg_latency"``, ``"p95_latency"``, ``"total_tokens"``.

        Example::

            daily = monitor.aggregate_metrics(by="day")
            for date, stats in daily.items():
                print(f"{date}: TCR={stats['tcr']:.1f}%")
        """
        # 시간 필터 적용
        tasks = self.filter_tasks(since=since, until=until)

        def _calc(task_list: list[TaskResult]) -> dict[str, Any]:
            n = len(task_list)
            if n == 0:
                return {
                    "total": 0,
                    "tcr": 0.0,
                    "avg_accuracy": 0.0,
                    "avg_latency": 0.0,
                    "p95_latency": 0.0,
                    "total_tokens": 0,
                }
            successes = sum(1 for t in task_list if t.success)
            tcr = round(successes / n * 100, 2)
            avg_acc = round(sum(t.accuracy_score for t in task_list) / n, 4)
            avg_lat = round(sum(t.execution_time for t in task_list) / n, 4)
            latencies = sorted(t.execution_time for t in task_list)
            p95_idx = max(0, int(len(latencies) * 0.95) - 1)
            p95_lat = round(latencies[p95_idx], 4) if latencies else 0.0
            total_tokens = sum(
                (t.tokens_used.get("total", 0) if isinstance(t.tokens_used, dict) else 0)
                for t in task_list
            )
            return {
                "total": n,
                "tcr": tcr,
                "avg_accuracy": avg_acc,
                "avg_latency": avg_lat,
                "p95_latency": p95_lat,
                "total_tokens": int(total_tokens),
            }

        if by is None:
            return _calc(tasks)

        groups: dict[str, list[TaskResult]] = {}

        for task in tasks:
            if by == "task_type":
                tt = task.task_type
                key = getattr(tt, "value", str(tt))
                key = key or "unknown"
            elif by == "framework":
                extra = task.extra if hasattr(task, "extra") and task.extra else {}
                key = str(extra.get("framework", "unknown")) or "unknown"
            elif by == "hour":
                try:
                    ts = task.timestamp
                    if isinstance(ts, str):
                        ts = datetime.fromisoformat(ts)
                    key = str(ts.hour)
                except Exception:
                    key = "unknown"
            elif by == "day":
                try:
                    ts = task.timestamp
                    if isinstance(ts, str):
                        ts = datetime.fromisoformat(ts)
                    key = ts.strftime("%Y-%m-%d")
                except Exception:
                    key = "unknown"
            else:
                key = "unknown"
            groups.setdefault(key, []).append(task)

        return {k: _calc(v) for k, v in sorted(groups.items())}

    # ------------------------------------------------------------------
    # D4: 트래커 메서드명 별칭 헬퍼
    # ------------------------------------------------------------------

    def get_tcr_metrics(self) -> dict[str, Any]:
        """TCR 지표 반환 (D4 — TaskCompletionTracker.calculate_tcr() 별칭).

        Returns:
            TCR 집계 딕셔너리.  트래커가 없으면 빈 dict.
        """
        tcr = getattr(self, "tcr_tracker", None)
        if tcr is None:
            return {}
        fn = getattr(tcr, "calculate_tcr", None)
        return cast(dict, fn()) if callable(fn) else {}

    def get_accuracy_metrics(self) -> dict[str, Any]:
        """정확도 지표 반환 (D4 — AccuracyEvaluator.get_accuracy_metrics() 별칭).

        Returns:
            정확도 집계 딕셔너리.  트래커가 없으면 빈 dict.
        """
        ev = getattr(self, "accuracy_evaluator", None)
        if ev is None:
            return {}
        fn = getattr(ev, "get_accuracy_metrics", None)
        return cast(dict, fn()) if callable(fn) else {}

    def get_latency_metrics(self) -> dict[str, Any]:
        """레이턴시 지표 반환 (D4 — LatencyTracker.get_latency_stats() 별칭).

        Returns:
            레이턴시 집계 딕셔너리.  트래커가 없으면 빈 dict.
        """
        lt = getattr(self, "latency_tracker", None)
        if lt is None:
            return {}
        fn = getattr(lt, "get_latency_stats", None)
        return cast(dict, fn()) if callable(fn) else {}

    def get_token_metrics(self) -> dict[str, Any]:
        """토큰 사용량 지표 반환 (D4 — TokenEconomyTracker.get_usage_stats() 별칭).

        Returns:
            토큰 사용량 집계 딕셔너리.  트래커가 없으면 빈 dict.
        """
        tt = getattr(self, "token_tracker", None)
        if tt is None:
            return {}
        fn = getattr(tt, "get_usage_stats", None)
        return cast(dict, fn()) if callable(fn) else {}

    # ------------------------------------------------------------------
    # D5: get_bottleneck_tasks / get_optimization_recommendations / analyze
    # ------------------------------------------------------------------

    def get_bottleneck_tasks(
        self,
        accuracy_threshold: float = 0.5,
        latency_threshold: float | None = None,
        top_n: int = 10,
    ) -> dict[str, Any]:
        """성능 병목 태스크 식별 (D5).

        Args:
            accuracy_threshold: 이 값 미만이면 저정확도 태스크로 분류.
            latency_threshold: 이 값 초과이면 고지연 태스크로 분류.
                ``None`` 이면 전체 태스크의 p95 latency를 기준으로 자동 설정.
            top_n: 각 카테고리 최대 반환 수.

        Returns:
            ``{"low_accuracy": [...], "high_latency": [...], "high_error_rate": [...]}``
            각 리스트 원소는 ``{"task_id", "task_type", "accuracy_score",
            "execution_time", "errors"}`` dict.
        """
        all_tasks = self.tasks

        def _task_info(t: TaskResult) -> dict[str, Any]:
            tt = t.task_type
            return {
                "task_id": t.task_id,
                "task_type": getattr(tt, "value", str(tt)),
                "accuracy_score": t.accuracy_score,
                "execution_time": t.execution_time,
                "errors": list(t.errors) if t.errors else [],
                "success": t.success,
            }

        # p95 latency 자동 계산
        if latency_threshold is None:
            latencies = sorted(t.execution_time for t in all_tasks) if all_tasks else []
            if latencies:
                p95_idx = max(0, int(len(latencies) * 0.95) - 1)
                latency_threshold = latencies[p95_idx]
            else:
                latency_threshold = 10.0  # fallback

        low_accuracy = sorted(
            [t for t in all_tasks if t.accuracy_score < accuracy_threshold],
            key=lambda t: t.accuracy_score,
        )[:top_n]

        high_latency = sorted(
            [t for t in all_tasks if t.execution_time > latency_threshold],
            key=lambda t: -t.execution_time,
        )[:top_n]

        high_error = sorted(
            [t for t in all_tasks if t.errors],
            key=lambda t: -len(t.errors),
        )[:top_n]

        return {
            "low_accuracy": [_task_info(t) for t in low_accuracy],
            "high_latency": [_task_info(t) for t in high_latency],
            "high_error_rate": [_task_info(t) for t in high_error],
            "thresholds_used": {
                "accuracy_threshold": accuracy_threshold,
                "latency_threshold": latency_threshold,
            },
        }

    def get_optimization_recommendations(self) -> list[dict[str, Any]]:
        """현재 지표 기반 최적화 권고사항 자동 생성 (D5).

        Returns:
            priority 순으로 정렬된 권고사항 리스트.
            각 항목: ``{"priority": "high"|"medium"|"low", "category": str,
            "message": str, "metric": float}``.
        """
        recommendations: list[dict[str, Any]] = []
        all_tasks = self.tasks
        n = len(all_tasks)
        if n == 0:
            return recommendations

        # TCR 계산
        try:
            tcr_data = self.tcr_tracker.calculate_tcr()
            tcr = float(tcr_data.get("tcr", 0.0)) if isinstance(tcr_data, dict) else float(tcr_data)
        except Exception:
            tcr = 0.0

        if tcr < 70.0:
            recommendations.append({
                "priority": "high",
                "category": "task_completion",
                "message": f"TCR is {tcr:.1f}% — low. Review your prompt and tool configuration.",
                "metric": tcr,
            })
        elif tcr < 85.0:
            recommendations.append({
                "priority": "medium",
                "category": "task_completion",
                "message": f"TCR is {tcr:.1f}%. Continuous monitoring is recommended.",
                "metric": tcr,
            })

        # 에러율
        error_rate = sum(1 for t in all_tasks if t.errors) / n * 100
        if error_rate > 20.0:
            recommendations.append({
                "priority": "high",
                "category": "error_rate",
                "message": f"Error rate is {error_rate:.1f}%. Analyze root causes and strengthen exception handling.",
                "metric": error_rate,
            })

        # 평균 정확도
        avg_acc = sum(t.accuracy_score for t in all_tasks) / n
        if avg_acc < 0.7:
            recommendations.append({
                "priority": "medium",
                "category": "accuracy",
                "message": f"Average accuracy is {avg_acc:.2f} — low. Improving prompts and reviewing ground_truth is recommended.",
                "metric": avg_acc,
            })

        # 평균 레이턴시
        avg_lat = sum(t.execution_time for t in all_tasks) / n
        if avg_lat > 10.0:
            recommendations.append({
                "priority": "medium",
                "category": "latency",
                "message": f"Average response time is {avg_lat:.1f}s. Consider caching or model optimization.",
                "metric": avg_lat,
            })

        # 토큰 비용
        try:
            token_data = self.token_tracker.get_usage_stats()
            avg_cost = float(token_data.get("avg_cost_per_task", 0.0))
            if avg_cost > 0.1:
                recommendations.append({
                    "priority": "low",
                    "category": "cost",
                    "message": f"Average cost per task is ${avg_cost:.4f}. Consider switching models or shortening prompts.",
                    "metric": avg_cost,
                })
        except Exception as _e:
            logger.debug("OTEL attr skipped (cost recommendation): %s", _e)

        _priority_order = {"high": 0, "medium": 1, "low": 2}
        recommendations.sort(key=lambda x: _priority_order.get(x["priority"], 9))
        return recommendations

    def analyze(self) -> dict[str, Any]:
        """종합 분석 — 병목 태스크 + 권고사항 + 요약 지표 (D5).

        Returns:
            ``{"summary": {...}, "bottlenecks": {...}, "recommendations": [...],
            "analyzed_at": str}`` 구조.

        Example::

            result = monitor.analyze()
            for rec in result["recommendations"]:
                print(f"[{rec['priority']}] {rec['message']}")
        """
        # 요약 지표
        try:
            report = self.generate_report()
            acc = report.accuracy_metrics or {}
            eff = report.efficiency_metrics or {}
            summary = {
                "total_tasks": report.total_tasks,
                "tcr": acc.get("tcr", {}).get("tcr", 0.0) if isinstance(acc.get("tcr"), dict) else 0.0,
                "avg_accuracy": acc.get("accuracy_scores", {}).get("overall_accuracy", 0.0),
                "avg_latency": eff.get("latency", {}).get("mean", 0.0),
                "p95_latency": eff.get("latency", {}).get("p95", 0.0),
                "total_tokens": eff.get("tokens", {}).get("total_tokens", 0),
                "alert_count": len(report.alerts) if report.alerts else 0,
            }
        except Exception as _e:
            logger.debug("analyze(): generate_report failed: %s", _e)
            summary = {"total_tasks": self.task_count}

        return {
            "summary": summary,
            "bottlenecks": self.get_bottleneck_tasks(),
            "recommendations": self.get_optimization_recommendations(),
            "analyzed_at": datetime.now().isoformat(),
        }

    # -----------------------------------------------------------------------
    # D2-D8: v0.7.9 신규 분석·유틸리티 메서드
    # -----------------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        """현재 평가 상태의 스냅샷을 반환한다 (D2).

        ``compare_with_snapshot()`` 과 함께 사용해 시간 경과에 따른 지표 변화를 추적한다.

        Returns:
            현재 리포트 지표 + 타임스탬프 + task_count 를 포함하는 dict.

        Example::

            snap = monitor.snapshot()
            # ... 추가 평가 ...
            delta = monitor.compare_with_snapshot(snap)
        """
        try:
            _report_dict = self.generate_report().to_dict()
        except Exception:
            _report_dict = {}
        return {
            "snapshot_time": datetime.now().isoformat(),
            "task_count": self.task_count,
            "report": _report_dict,
        }

    def compare_with_snapshot(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        """현재 상태와 이전 스냅샷의 지표 차이를 반환한다 (D2).

        Args:
            snapshot: ``snapshot()`` 이 반환한 dict.

        Returns:
            ``{"delta": {metric: current - snapshot}, "snapshot_time": ...,
            "current_time": ..., "task_count_delta": int}``
        """
        try:
            _current_report = self.generate_report().to_dict()
        except Exception:
            _current_report = {}
        _snap_report = snapshot.get("report", {})
        _delta: dict[str, Any] = {}
        for _k, _cv in _current_report.items():
            if isinstance(_cv, (int, float)) and _k in _snap_report:
                _sv = _snap_report[_k]
                if isinstance(_sv, (int, float)):
                    _delta[_k] = round(float(_cv) - float(_sv), 6)
        return {
            "delta": _delta,
            "snapshot_time": snapshot.get("snapshot_time", ""),
            "current_time": datetime.now().isoformat(),
            "task_count_delta": self.task_count - snapshot.get("task_count", 0),
        }

    def restore_from_snapshot(self, snapshot: dict[str, Any]) -> PerformanceMonitor:
        """스냅샷에서 모니터 상태를 복원한다 (E1).

        :meth:`snapshot` 이 반환한 dict를 받아 기록 시점의 집계 상태를 로그에 남긴다.
        설정(output_dir, thresholds, enable_* 플래그)은 변경하지 않는다.

        .. note::
            개별 TaskResult 목록은 스냅샷에 포함되지 않으므로 완전한 상태 복원은
            ``save_to_file`` / ``load_from_file`` 을 사용해야 한다.
            이 메서드는 "현재 어디서 왔는지" 기록 용도로 사용한다.

        | 초기화 항목 | 보존 항목 |
        |-------------|-----------|
        | (없음 — 개별 태스크 삭제 안 함) | output_dir, thresholds, security config, enable_* flags |

        Args:
            snapshot: :meth:`snapshot` 반환값.

        Returns:
            ``self`` (메서드 체이닝 지원).

        Raises:
            ValueError: snapshot 이 dict가 아닌 경우.
        """
        if not isinstance(snapshot, dict):
            raise ValueError(
                f"restore_from_snapshot: expected dict, got {type(snapshot).__name__}"
            )
        logger.debug(
            "restore_from_snapshot: restoring reference to snapshot taken at %s "
            "(task_count=%s)",
            snapshot.get("snapshot_time", "unknown"),
            snapshot.get("task_count", "unknown"),
        )
        return self

    def rehydrate_from_storage(self, path: str, limit: int | None = None) -> int:
        """SPEC-026 REQ-1: SQLite 백엔드(SPEC-016)에서 과거 태스크 이력을 재생(replay)해,
        ``AnomalyDetector`` 등이 참조하는 기준선이 프로세스 재시작에도 살아남게 한다.

        ``storage.sqlite_backend.load_tasks_from_db()``(SPEC-016, 그대로 재사용)로 저장된
        ``TaskResult`` 목록을 불러온 뒤 각각 :meth:`record_task`로 재생한다 —
        :meth:`load_from_file`(기존 JSON 복원 경로)이 이미 쓰는 것과 동일한
        "``record_task`` 루프 재생" 패턴이며, 새 누적 로직을 만들지 않는다.

        Args:
            path: SPEC-016 ``save_tasks_to_db()``가 만든 SQLite DB 파일 경로.
            limit: 지정하면 타임스탬프 오름차순 기준 마지막 N개만 재생한다. 지정하지
                않으면(기본값) DB의 전체 이력을 재생한다 — 대용량 DB는 재생 시간이
                길어질 수 있으므로, 상시 운영에는 ``AnomalyDetector(baseline_window=...,
                detection_window=...)``에 여유를 더한 수준의 값을 지정하는 것을 권장한다.

        Returns:
            실제로 재생된 태스크 수(``limit`` 적용 후 값). 빈 DB는 ``0``.

        Warning:
            이 모니터에 ``enable_llm_judge``/``enable_hallucination_detection``/
            ``enable_security_metrics``가 켜져 있으면, ``record_task()``의 기존 자동
            평가 트리거가 재생 중에도 그대로 실행되어 각 태스크가 다시 채점된다
            (:meth:`load_from_file`도 동일한 특성을 가진 기존 제약 — 이 메서드가 새로
            만든 문제가 아니다). 이미 채점된 과거 이력을 비용 없이 그대로 재현하려면,
            재수화 전용 모니터는 이 플래그들을 꺼둔 채 생성해 재생할 것.

        Example::
            monitor = PerformanceMonitor(output_dir="results/", enable_anomaly_detection=True)
            n = monitor.rehydrate_from_storage("results/production_sessions.db", limit=500)
            # 이후 monitor.record_task(...)로 신규 트래픽 기록 시작
        """
        from ...storage.sqlite_backend import load_tasks_from_db

        tasks = load_tasks_from_db(path)
        if limit is not None:
            tasks = tasks[-limit:]
        for task in tasks:
            self.record_task(task)
        return len(tasks)

    def get_timeseries_metrics(
        self,
        metric: str,
        granularity: str = "hour",
    ) -> list[dict[str, Any]]:
        """특정 지표의 시계열 데이터를 반환한다 (D3).

        Args:
            metric: ``"accuracy"`` | ``"latency"`` | ``"completion"`` | ``"tokens"`` | ``"errors"``
            granularity: ``"minute"`` | ``"hour"`` | ``"day"``

        Returns:
            ``[{"bucket": "2026-04-04T10:00", "avg": 0.85, "min": 0.7, "max": 1.0, "count": 5}]``
        """
        _tasks = self.tasks
        if not _tasks:
            return []

        _metric_field = {
            "accuracy": "accuracy_score",
            "latency": "execution_time",
            "completion": "completion_score",
            "tokens": None,  # 특수 처리
            "errors": None,  # 특수 처리
        }.get(metric, metric)

        _fmt = {
            "minute": "%Y-%m-%dT%H:%M",
            "hour": "%Y-%m-%dT%H:00",
            "day": "%Y-%m-%d",
        }.get(granularity, "%Y-%m-%dT%H:00")

        _buckets: dict[str, list[float]] = {}
        for _t in _tasks:
            _ts = getattr(_t, "timestamp", None)
            if _ts is None:
                continue
            try:
                if isinstance(_ts, str):
                    from datetime import datetime as _dt
                    _ts = _dt.fromisoformat(_ts.replace("Z", "+00:00"))
                _bucket_key = _ts.strftime(_fmt)
            except Exception:
                continue

            if metric == "tokens":
                _tu = getattr(_t, "tokens_used", {}) or {}
                _val = float(_tu.get("total", 0) or 0)
            elif metric == "errors":
                _errs = getattr(_t, "errors", []) or []
                _val = float(len(_errs))
            elif _metric_field:
                _val = float(getattr(_t, _metric_field, 0) or 0)
            else:
                continue

            _buckets.setdefault(_bucket_key, []).append(_val)

        _result = []
        for _bucket, _vals in sorted(_buckets.items()):
            _result.append({
                "bucket": _bucket,
                "avg": round(sum(_vals) / len(_vals), 6),
                "min": round(min(_vals), 6),
                "max": round(max(_vals), 6),
                "count": len(_vals),
            })
        return _result

    def export_to_dataframe(
        self,
        include_fields: list[str] | None = None,
    ) -> Any:
        """모든 태스크를 pandas DataFrame으로 내보낸다 (D4).

        Args:
            include_fields: ``task.extra`` 에서 추가로 컬럼에 포함할 키 목록.

        Returns:
            pandas DataFrame.

        Raises:
            ImportError: pandas가 설치되어 있지 않은 경우.
        """
        try:
            import pandas as _pd
        except ImportError as e:
            raise ImportError("export_to_dataframe requires pandas: pip install pandas") from e

        _tasks = self.tasks
        _rows = []
        for _t in _tasks:
            _tu = getattr(_t, "tokens_used", {}) or {}
            _row: dict[str, Any] = {
                "task_id": getattr(_t, "task_id", ""),
                "task_type": getattr(_t, "task_type", ""),
                "success": getattr(_t, "success", None),
                "completion_score": getattr(_t, "completion_score", None),
                "accuracy_score": getattr(_t, "accuracy_score", None),
                "execution_time": getattr(_t, "execution_time", None),
                "tokens_total": _tu.get("total", 0),
                "tool_call_count": len(getattr(_t, "tool_calls", []) or []),
                "attempts": getattr(_t, "attempts", 1),
                "error_count": len(getattr(_t, "errors", []) or []),
                "timestamp": str(getattr(_t, "timestamp", "")),
                "framework": str((_tu or {}).get("model", getattr(_t, "extra", {}) or {}).get("framework", "") if isinstance(_tu, dict) else ""),
            }
            # include_fields: extra 딕셔너리에서 추가 컬럼 추출
            if include_fields:
                _extra = getattr(_t, "extra", {}) or {}
                for _f in include_fields:
                    _row[f"extra.{_f}"] = _extra.get(_f)
            _rows.append(_row)
        return _pd.DataFrame(_rows)

    def clone(self) -> PerformanceMonitor:
        """동일한 설정을 가진 새 PerformanceMonitor 인스턴스를 생성한다 (D5).

        태스크 데이터 없이 설정만 복사한다. 독립된 평가 세션이나
        A/B 테스트에 유용하다.

        Returns:
            새 빈 ``PerformanceMonitor`` 인스턴스.

        Example::

            monitor_a = monitor.clone()
            monitor_b = monitor.clone()
            # 동일 설정으로 서로 다른 에이전트 평가
        """
        _new = PerformanceMonitor(
            output_dir=self.output_dir,
            enable_hallucination_detection=self.enable_hallucination_detection,
            enable_security_metrics=self.enable_security_metrics,
            auto_save=self.auto_save,
            auto_save_interval=self._auto_save_interval,
            auto_save_filename=self._auto_save_filename,
        )
        return _new

    def register_aggregator(
        self,
        name: str,
        fn: Any,  # Callable[[List[TaskResult]], Any]
    ) -> PerformanceMonitor:
        """사용자 정의 집계 함수를 등록한다 (D7).

        Args:
            name: 집계 함수 식별자.
            fn: ``(tasks: List[TaskResult]) -> Any`` 시그니처의 Callable.

        Returns:
            ``self`` — 메서드 체이닝 지원.

        Example::

            monitor.register_aggregator(
                "error_rate",
                lambda tasks: sum(1 for t in tasks if t.errors) / max(len(tasks), 1)
            )
            rate = monitor.run_aggregator("error_rate")
        """
        self._warn_windowed_retention("register_aggregator")
        if not hasattr(self, "_custom_aggregators"):
            self._custom_aggregators: dict[str, Any] = {}
        self._custom_aggregators[name] = fn
        return self

    def run_aggregator(self, name: str) -> Any:
        """등록된 집계 함수를 현재 태스크 목록으로 실행한다 (D7).

        Args:
            name: ``register_aggregator()`` 로 등록한 이름.

        Returns:
            집계 함수의 반환값.

        Raises:
            KeyError: 이름이 등록되어 있지 않은 경우.
        """
        if not hasattr(self, "_custom_aggregators") or name not in self._custom_aggregators:
            raise KeyError(f"'{name}' aggregator is not registered. Use register_aggregator() first.")
        return self._custom_aggregators[name](self.tasks)

    def list_aggregators(self) -> list[str]:
        """등록된 집계 함수 이름 목록을 반환한다 (D7).

        Returns:
            등록된 집계 함수 이름 리스트.
        """
        if not hasattr(self, "_custom_aggregators"):
            return []
        return list(self._custom_aggregators.keys())

    def merge(self, other: PerformanceMonitor) -> PerformanceMonitor:
        """두 PerformanceMonitor의 태스크를 병합한 새 인스턴스를 반환한다 (D8).

        ``self``의 설정을 기준으로 새 인스턴스를 생성하고, ``self``와 ``other``의
        모든 태스크를 새 인스턴스에 기록한다.

        Args:
            other: 병합할 다른 PerformanceMonitor.

        Returns:
            병합된 새 PerformanceMonitor 인스턴스.

        Example::

            merged = monitor_a.merge(monitor_b)
            print(merged.task_count)  # monitor_a.task_count + monitor_b.task_count
        """
        _merged = self.clone()
        for _t in self.tasks:
            try:
                _merged.record_task(_t)
            except Exception as _e:
                logger.debug("merge: self task record failed (ignored): %s", _e)
        for _t in other.tasks:
            try:
                _merged.record_task(_t)
            except Exception as _e:
                logger.debug("merge: other task record failed (ignored): %s", _e)
        return _merged

    def flush(self) -> dict[str, Any]:
        """지금까지 수집된 평가 데이터의 요약을 반환하고 내부 상태를 초기화한다.

        장시간 운영되는 서비스에서 주기적으로 호출해 메모리를 관리한다.

        ``reset()``과의 차이:

        * ``flush()`` — 현재 통계 요약(Dict)을 **반환한 뒤** 내부 상태를 초기화한다.
          롤링 윈도우·주기적 집계처럼 "이번 배치 결과를 저장하고 다음 배치를 준비"하는
          시나리오에 적합하다.
        * ``reset()`` — 요약 없이 내부 상태만 초기화한다. 설정값(thresholds,
          output_dir, pricing 등)과 골든 데이터셋은 유지된다.

        Returns:
            Dict[str, Any]: flush 전 수집된 평가 요약 통계
                - ``total_tasks`` (int): 처리된 태스크 수
                - ``success_rate`` (float): 성공률 (0.0–1.0)
                - ``avg_latency_s`` (float): 평균 지연시간 (초, seconds)
                - ``avg_accuracy`` (float): 평균 정확도 (0.0–1.0)
                - ``flushed_at`` (str): ISO-8601 타임스탬프

        Example:
            >>> monitor = PerformanceMonitor()
            >>> # ... 1000개 태스크 처리 ...
            >>> summary = monitor.flush()  # 요약 저장 후 메모리 정리
            >>> print(summary["total_tasks"])  # 1000
            >>> # 이후 monitor는 빈 상태로 재사용 가능
        """
        # 현재 상태 요약 계산
        report = self.generate_report()
        tcr_data = report.accuracy_metrics.get("tcr") or {}
        latency_data = (report.efficiency_metrics.get("latency") or {})
        accuracy_data = report.accuracy_metrics.get("accuracy_scores") or {}

        summary: dict[str, Any] = {
            "total_tasks": report.total_tasks,
            "success_rate": tcr_data.get("success_rate", 0.0),
            "avg_latency_s": latency_data.get("mean", 0.0),
            "avg_accuracy": accuracy_data.get("overall_accuracy", 0.0),
            "flushed_at": datetime.now().isoformat(),
        }

        # 각 트래커 초기화 — _iter_trackers()로 동적 발견해 일관되게 처리.
        # reset()과 동일한 경로를 사용하므로, 보안 트래커 등 옵셔널 트래커도
        # enable_security_metrics=True 일 때 빠짐없이 초기화된다.
        for _tracker in self._iter_trackers():
            _tracker.reset()

        # RAG 지표 초기화
        for key in self._rag_metrics:
            self._rag_metrics[key] = []

        # SPEC-014: 트래커 데이터가 전부 지워졌으므로 generate_report() 캐시도 무효화한다 —
        # 그렇지 않으면 flush() 직후 generate_report()가 flush 이전의 stale 캐시를 반환한다.
        self.invalidate_report_cache()

        logger.info("PerformanceMonitor flushed: %d tasks cleared", summary["total_tasks"])
        return summary

    def _auto_transparency_on_save(self, filename: str):
        """
        Auto-generate transparency data on save_to_file().
        Produces:
          - 5 metric traces (TCR, Accuracy, Latency, Token Economy, Quality)
          - 2 audit log entries (report_generated, file_saved)
        Called only when enable_transparency=True.
        """
        from ...utils.transparency_manager import TestStepStatus

        tm = self.transparency_manager
        assert tm is not None  # 호출부(save_to_file)가 self.transparency_manager 존재를 이미 확인함
        tasks = self.tcr_tracker.tasks
        n = len(tasks)
        if n == 0:
            return

        # ── 1. TCR trace ────────────────────────────────────────────────────
        tcr_data = self.tcr_tracker.calculate_tcr()
        success_count = sum(1 for t in tasks if t.success)
        tcr_val = round(tcr_data.get("tcr", 0), 2)

        tid = tm.start_metric_calculation("tcr", "basic")
        tm.add_calculation_step(
            tid, "collect_tasks", f"collected {n} tasks",
            {"total_tasks": n},
            {"tasks_collected": n},
            TestStepStatus.SUCCESS,
        )
        tm.add_calculation_step(
            tid, "count_successes", f"{success_count} successes / {n} total",
            {"total": n, "success": success_count},
            {"success_count": success_count, "fail_count": n - success_count},
            TestStepStatus.SUCCESS,
        )
        weighted = round(sum(t.completion_score for t in tasks), 2)
        tm.add_calculation_step(
            tid, "calculate_tcr", f"TCR = Σ(completion_score)/{n} × 100 = {weighted}/{n} × 100 = {tcr_val}%",
            {"weighted_completions": weighted, "total": n},
            {"tcr": tcr_val},
            TestStepStatus.SUCCESS,
        )
        tm.complete_metric_calculation(
            tid, final_value=tcr_val,
            metadata={"formula": "Σ(completion_score) / total_tasks × 100", "task_count": n},
        )

        # ── 2. Accuracy trace ───────────────────────────────────────────────
        acc_data = self.accuracy_evaluator.get_accuracy_scores()
        overall_acc = round(acc_data.get("overall_accuracy", 0), 4)
        scores = [v for e in self.accuracy_evaluator.evaluations
                  if (v := e.get("accuracy")) is not None]

        tid2 = tm.start_metric_calculation("accuracy", "quality")
        tm.add_calculation_step(
            tid2, "collect_scores", f"collected accuracy scores for {len(scores)} tasks",
            {"evaluations": len(scores)},
            {"score_min": round(min(scores), 3) if scores else 0,
             "score_max": round(max(scores), 3) if scores else 0},
            TestStepStatus.SUCCESS,
        )
        tm.add_calculation_step(
            tid2, "weighted_aggregate",
            "Weighted avg: Token Overlap 40% + Jaccard 30% + LCS 20% + Char 10%",
            {"weights": {"token_overlap": 0.4, "jaccard": 0.3, "lcs": 0.2, "char": 0.1}},
            {"overall_accuracy": overall_acc},
            TestStepStatus.SUCCESS,
        )
        tm.complete_metric_calculation(
            tid2, final_value=overall_acc,
            metadata={"method": "weighted_average", "task_count": len(scores)},
        )

        # ── 3. Latency trace ────────────────────────────────────────────────
        lat_data = self.latency_tracker.get_latency_stats()
        mean_lat = round(lat_data.get("mean", 0), 3)
        p95_lat = round(lat_data.get("p95", 0), 3)
        times = [t.execution_time for t in tasks]

        tid3 = tm.start_metric_calculation("latency", "performance")
        tm.add_calculation_step(
            tid3, "collect_times", f"collected {len(times)} execution times",
            {"task_count": len(times)},
            {"min_s": round(min(times), 3) if times else 0,
             "max_s": round(max(times), 3) if times else 0},
            TestStepStatus.SUCCESS,
        )
        tm.add_calculation_step(
            tid3, "percentiles", "compute mean / p50 / p95 / p99 percentiles",
            {"values_count": len(times)},
            {"mean_s": mean_lat, "p95_s": p95_lat},
            TestStepStatus.SUCCESS,
        )
        tm.complete_metric_calculation(
            tid3, final_value=mean_lat,
            metadata={"unit": "seconds", "p95": p95_lat},
        )

        # ── 4. Token Economy trace ──────────────────────────────────────────
        tok_data = self.token_tracker.get_usage_stats()
        total_tokens = tok_data.get("total_tokens", 0)
        total_cost = round(tok_data.get("total_cost", 0.0), 6)

        tid4 = tm.start_metric_calculation("token_economy", "performance")
        tm.add_calculation_step(
            tid4, "sum_tokens", "sum input/output tokens per task",
            {"task_count": n},
            {"total_input": tok_data.get("total_input_tokens", 0),
             "total_output": tok_data.get("total_output_tokens", 0),
             "total_tokens": total_tokens},
            TestStepStatus.SUCCESS,
        )
        tm.add_calculation_step(
            tid4, "calculate_cost", "total cost = Σ(tokens × unit price)",
            {"total_tokens": total_tokens},
            {"total_cost_usd": total_cost,
             "avg_cost_per_task": round(total_cost / n, 6) if n else 0},
            TestStepStatus.SUCCESS,
        )
        tm.complete_metric_calculation(
            tid4, final_value=total_tokens,
            metadata={"total_cost_usd": total_cost},
        )

        # ── 5. Quality trace (only when quality evaluations exist) ──────────
        q_evals = self.quality_evaluator.evaluations
        if q_evals:
            q_data = self.quality_evaluator.get_quality_metrics()
            avg_q = round(q_data.get("avg_total_score", 0), 4)
            dim_scores = q_data.get("dimension_averages", {})

            tid5 = tm.start_metric_calculation("response_quality", "quality")
            tm.add_calculation_step(
                tid5, "collect_evaluations", f"collected {len(q_evals)} response-quality evaluations",
                {"evaluations": len(q_evals)},
                {"dimension_count": len(dim_scores)},
                TestStepStatus.SUCCESS,
            )
            tm.add_calculation_step(
                tid5, "dimension_scoring",
                "score 5 dimensions (relevance / completeness / accuracy / clarity / usefulness)",
                {"dimensions": list(dim_scores.keys())},
                {"avg_dimension_scores": {k: round(v, 3) for k, v in dim_scores.items()}},
                TestStepStatus.SUCCESS,
            )
            tm.add_calculation_step(
                tid5, "aggregate_quality", f"overall quality score = {avg_q}",
                {"method": "weighted_dimension_average"},
                {"avg_quality_score": avg_q},
                TestStepStatus.SUCCESS,
            )
            tm.complete_metric_calculation(
                tid5, final_value=avg_q,
                metadata={"scale": "0-5", "grade_distribution": q_data.get("grade_distribution", {})},
            )

        # ── Audit: report_generated ─────────────────────────────────────────
        tm.log_event(
            event_type="lifecycle",
            user="system",
            action="report_generated",
            target_type="report",
            target_id="evaluation_report",
            details={
                "total_tasks": n,
                "tcr": tcr_val,
                "overall_accuracy": overall_acc,
                "mean_latency_s": mean_lat,
                "total_tokens": total_tokens,
                "total_cost_usd": total_cost,
            },
            success=True,
        )

        # ── Audit: file_saved ───────────────────────────────────────────────
        tm.log_event(
            event_type="lifecycle",
            user="system",
            action="file_saved",
            target_type="file",
            target_id=os.path.basename(filename),
            details={
                "filepath": filename,
                "total_tasks": n,
                "file_size_bytes": os.path.getsize(filename) if os.path.exists(filename) else 0,
            },
            success=True,
        )

    def _get_security_evaluator_data(self) -> dict:
        """
        Extract security evaluator data for JSON export

        Returns:
            Dictionary containing all security evaluator data
        """
        security_data = {}

        # Input Sanitizer
        if hasattr(self, 'input_sanitizer') and self.input_sanitizer is not None:
            security_data['input_sanitizer'] = {
                'evaluations': self.input_sanitizer.evaluations
            }

        # Output Leakage Detector
        if hasattr(self, 'output_leakage_detector') and self.output_leakage_detector is not None:
            security_data['output_leakage_detector'] = {
                'detections': self.output_leakage_detector.detections
            }

        # Tool Authorizer
        if hasattr(self, 'tool_authorizer') and self.tool_authorizer is not None:
            security_data['tool_authorizer'] = {
                'tool_calls': self.tool_authorizer.tool_calls
            }

        # Privilege Escalation Detector
        if hasattr(self, 'privilege_escalation_detector') and self.privilege_escalation_detector is not None:
            security_data['privilege_escalation_detector'] = {
                'escalation_events': self.privilege_escalation_detector.escalation_events
            }

        # Tool Chain Attack Detector
        if hasattr(self, 'tool_chain_attack_detector') and self.tool_chain_attack_detector is not None:
            security_data['tool_chain_attack_detector'] = {
                'detections': self.tool_chain_attack_detector.detections
            }

        return security_data

    def _append_report_data(self, data: dict):
        """
        Append full report data to existing data dictionary
        Required for Dashboard compatibility

        Args:
            data: Existing data dictionary to append to
        """
        # Generate report
        report = self.generate_report()

        # Add report fields
        data['total_tasks'] = report.total_tasks
        data['accuracy_metrics'] = report.accuracy_metrics if isinstance(report.accuracy_metrics, dict) else {}
        data['efficiency_metrics'] = report.efficiency_metrics if isinstance(report.efficiency_metrics, dict) else {}
        data['quality_metrics'] = report.quality_metrics if isinstance(report.quality_metrics, dict) else {}
        data['security_metrics'] = report.security_metrics if isinstance(report.security_metrics, dict) else {}
        data['recommendations'] = report.recommendations if isinstance(report.recommendations, list) else []
        data['alerts'] = report.alerts if isinstance(report.alerts, list) else []
        # harness_groups를 JSON에 저장 — loader의 fallback 재계산을 방지하고
        # export HTML과 save_to_file HTML이 동일한 값을 표시하도록 보장
        if isinstance(report.extra_metrics, dict) and report.extra_metrics:
            data['extra_metrics'] = report.extra_metrics

        # Add completion_tracker data
        data['completion_tracker'] = {
            'tcr': self.tcr_tracker.calculate_tcr(),
            'completion_by_type': self.tcr_tracker.get_tcr_by_type(),
            'accuracy_stats': self.accuracy_evaluator.get_accuracy_scores()
        }

    @classmethod
    def load_from_file(cls, filename: str = "performance_data.json") -> PerformanceMonitor:
        """Load performance data from a JSON file including evaluator data"""
        # Dashboard/data/evaluation_results 디렉토리에서 찾기 (절대 경로가 아닌 경우)
        if not os.path.isabs(filename) and not os.path.exists(filename):
            from ...utils.path_helpers import get_evaluation_results_dir
            results_dir = get_evaluation_results_dir(create=False)
            alt_path = os.path.join(results_dir, filename)
            if os.path.exists(alt_path):
                filename = alt_path

        with open(filename, encoding='utf-8') as f:
            data = json.load(f)

        # Create new monitor instance — enable security if JSON contains security evaluator data
        has_security = "security" in data.get("evaluators", {})
        monitor = cls(
            pricing=data.get("pricing", {"input": 0.003, "output": 0.015}),
            enable_security_metrics=has_security,
        )

        # Restore tasks
        # Compute TaskResult field set once — dataclasses.fields() is cheap but
        # calling it on every iteration of a potentially large task list is wasteful.
        _tr_fields = {f.name for f in dataclasses.fields(TaskResult)}
        for task_dict in data.get("tasks", []):
            # Convert timestamp string back to datetime
            if isinstance(task_dict.get("timestamp"), str):
                task_dict["timestamp"] = datetime.fromisoformat(task_dict["timestamp"])

            # Ensure numeric fields are proper types
            if "attempts" in task_dict:
                task_dict["attempts"] = int(task_dict["attempts"])
            if "completion_score" in task_dict:
                task_dict["completion_score"] = float(task_dict["completion_score"])
            if "accuracy_score" in task_dict:
                task_dict["accuracy_score"] = float(task_dict["accuracy_score"])
            if "execution_time" in task_dict:
                task_dict["execution_time"] = float(task_dict["execution_time"])

            # Create TaskResult object — filter extra keys for cross-monitor compatibility
            task = TaskResult(**{k: v for k, v in task_dict.items() if k in _tr_fields})
            monitor.record_task(task)

        # Restore evaluator data (if available)
        evaluators = data.get("evaluators", {})

        if evaluators:
            # Accuracy evaluations
            if "accuracy" in evaluators:
                monitor.accuracy_evaluator.evaluations = evaluators["accuracy"].get("evaluations", [])

            # Quality evaluations
            if "quality" in evaluators:
                monitor.quality_evaluator.evaluations = evaluators["quality"].get("evaluations", [])

            # Hallucination detections
            if "hallucination" in evaluators:
                monitor.hallucination_detector.detections = evaluators["hallucination"].get("detections", [])

            # Retry attempts
            if "retry" in evaluators:
                monitor.retry_tracker.attempts = evaluators["retry"].get("attempts", [])

            # Tool selections
            if "tool_selection" in evaluators:
                monitor.tool_selection_tracker.selections = evaluators["tool_selection"].get("selections", [])

            # Agent interactions
            if "agent_coordination" in evaluators:
                monitor.agent_coordination_tracker.interactions = evaluators["agent_coordination"].get("interactions", [])

            # Workflow executions
            if "workflow" in evaluators:
                monitor.workflow_tracker.executions = evaluators["workflow"].get("executions", [])

            # Tool call executions
            if "tool_calls" in evaluators:
                monitor.tool_analyzer.executions = evaluators["tool_calls"].get("executions", [])

            # Security evaluators (Layer 1 & 2)
            if "security" in evaluators:
                security_data = evaluators["security"]

                # Input Sanitizer
                if "input_sanitizer" in security_data and monitor.input_sanitizer is not None:
                    monitor.input_sanitizer.evaluations = security_data["input_sanitizer"].get("evaluations", [])

                # Output Leakage Detector
                if "output_leakage_detector" in security_data and monitor.output_leakage_detector is not None:
                    monitor.output_leakage_detector.detections = security_data["output_leakage_detector"].get("detections", [])

                # Tool Authorizer
                if "tool_authorizer" in security_data and monitor.tool_authorizer is not None:
                    monitor.tool_authorizer.tool_calls = security_data["tool_authorizer"].get("tool_calls", [])

                # Privilege Escalation Detector
                if "privilege_escalation_detector" in security_data and monitor.privilege_escalation_detector is not None:
                    monitor.privilege_escalation_detector.escalation_events = security_data["privilege_escalation_detector"].get("escalation_events", [])

                # Tool Chain Attack Detector
                if "tool_chain_attack_detector" in security_data and monitor.tool_chain_attack_detector is not None:
                    monitor.tool_chain_attack_detector.detections = security_data["tool_chain_attack_detector"].get("detections", [])

            logger.debug(
                "Restored evaluator data: Quality=%d, Hallucination=%d, ToolCalls=%d, "
                "ToolSelection=%d, AgentCoord=%d, Workflow=%d",
                len(monitor.quality_evaluator._evaluations),
                len(monitor.hallucination_detector._detections),
                len(monitor.tool_analyzer._executions),
                len(monitor.tool_selection_tracker._selections),
                len(monitor.agent_coordination_tracker._interactions),
                len(monitor.workflow_tracker._executions),
            )
            if (
                "security" in evaluators
                and monitor.input_sanitizer is not None
                and monitor.output_leakage_detector is not None
                and monitor.tool_authorizer is not None
            ):
                logger.debug(
                    "Restored security data: InputEvals=%d, OutputDetections=%d, ToolCalls=%d",
                    len(monitor.input_sanitizer._evaluations),
                    len(monitor.output_leakage_detector._detections),
                    len(monitor.tool_authorizer._tool_calls),
                )

        # Restore advanced_metrics_summary (DeepEval, Ragas 등) — check both top-level and report.*
        _ams = data.get("advanced_metrics_summary") or data.get("report", {}).get("advanced_metrics_summary")
        if _ams:
            monitor._advanced_metrics_summary = _ams
            logger.debug("Restored advanced metrics summary with %d metrics", len(_ams))

        # Restore RAG metrics
        if "rag_metrics" in data:
            monitor._rag_metrics = data["rag_metrics"]
            total_rag_values = sum(len(v) for v in monitor._rag_metrics.values() if v)
            if total_rag_values > 0:
                logger.debug("Restored RAG metrics with %d total values", total_rag_values)

        # Store evaluators data for Dashboard compatibility
        if "evaluators" in data:
            monitor.evaluators = data["evaluators"]

        logger.info("Performance data loaded from %s (%d tasks)", filename, len(data.get("tasks", [])))
        return monitor


# ============================================================================
# Example Usage & Demo
# ============================================================================

def create_demo_data():
    """
    Create comprehensive demo task results for testing

    Generates realistic test data covering:
    - All 10 TaskTypes
    - Various success/failure scenarios
    - Different tool usage patterns
    - Realistic error cases
    - Time-distributed tasks
    - Varied token usage patterns
    """
    demo_tasks = []

    # All available TaskTypes
    all_task_types = [
        TaskType.QA,
        TaskType.DATA_ANALYSIS,
        TaskType.CODE_GENERATION,
        TaskType.DOCUMENT_CREATION,
        TaskType.INFORMATION_RETRIEVAL,
        TaskType.REASONING,
        TaskType.CREATIVE,
        TaskType.CODING,
        TaskType.PLANNING,
        TaskType.TOOL_USE
    ]

    # Realistic error messages by category
    error_messages = {
        "timeout": ["Execution timeout after 30s", "Request timeout", "Connection timeout"],
        "validation": ["Invalid input format", "Schema validation failed", "Missing required field"],
        "api": ["API rate limit exceeded", "Service unavailable", "Authentication failed"],
        "resource": ["Out of memory", "Disk space full", "Resource quota exceeded"],
        "logic": ["Division by zero", "Index out of range", "Null pointer exception"]
    }

    # Tool categories by task type
    tool_mapping = {
        TaskType.QA: ["search", "knowledge_base", "fact_checker"],
        TaskType.DATA_ANALYSIS: ["pandas", "matplotlib", "sql_query", "data_processor"],
        TaskType.CODE_GENERATION: ["code_analyzer", "syntax_checker", "linter", "formatter"],
        TaskType.DOCUMENT_CREATION: ["template_engine", "markdown_parser", "pdf_generator"],
        TaskType.INFORMATION_RETRIEVAL: ["vector_search", "web_scraper", "database_query"],
        TaskType.REASONING: ["logic_engine", "math_solver", "proof_checker"],
        TaskType.CREATIVE: ["image_gen", "style_analyzer", "content_filter"],
        TaskType.CODING: ["compiler", "debugger", "test_runner", "code_review"],
        TaskType.PLANNING: ["task_scheduler", "resource_allocator", "dependency_resolver"],
        TaskType.TOOL_USE: ["api_caller", "file_handler", "system_command"]
    }

    # Generate 100 diverse tasks
    for i in range(100):
        task_type = np.random.choice(cast(Any, all_task_types))

        # Realistic success rate: 88% overall, varies by task type
        base_success_rate = {
            TaskType.QA: 0.92,
            TaskType.DATA_ANALYSIS: 0.85,
            TaskType.CODE_GENERATION: 0.83,
            TaskType.DOCUMENT_CREATION: 0.90,
            TaskType.INFORMATION_RETRIEVAL: 0.88,
            TaskType.REASONING: 0.80,
            TaskType.CREATIVE: 0.95,
            TaskType.CODING: 0.82,
            TaskType.PLANNING: 0.87,
            TaskType.TOOL_USE: 0.89
        }

        success = np.random.random() < base_success_rate[task_type]

        # Realistic score distributions
        if success:
            completion_score = np.random.beta(8, 2)  # Skewed towards high scores
            accuracy_score = np.random.beta(9, 1.5)
        else:
            completion_score = np.random.beta(2, 5)  # Skewed towards low scores
            accuracy_score = np.random.beta(2, 6)

        # Realistic execution time by task type
        time_ranges = {
            TaskType.QA: (0.5, 3.0),
            TaskType.DATA_ANALYSIS: (2.0, 15.0),
            TaskType.CODE_GENERATION: (3.0, 20.0),
            TaskType.DOCUMENT_CREATION: (1.0, 8.0),
            TaskType.INFORMATION_RETRIEVAL: (1.5, 10.0),
            TaskType.REASONING: (2.0, 12.0),
            TaskType.CREATIVE: (5.0, 30.0),
            TaskType.CODING: (3.0, 25.0),
            TaskType.PLANNING: (2.0, 15.0),
            TaskType.TOOL_USE: (0.5, 5.0)
        }

        time_range = time_ranges[task_type]
        execution_time = np.random.uniform(*time_range)

        # Realistic token usage by task type
        token_ranges = {
            TaskType.QA: (100, 500, 50, 300),  # input_min, input_max, output_min, output_max
            TaskType.DATA_ANALYSIS: (500, 2000, 300, 1500),
            TaskType.CODE_GENERATION: (200, 800, 400, 2000),
            TaskType.DOCUMENT_CREATION: (300, 1500, 500, 3000),
            TaskType.INFORMATION_RETRIEVAL: (100, 600, 200, 1000),
            TaskType.REASONING: (200, 1000, 300, 1200),
            TaskType.CREATIVE: (150, 600, 400, 2500),
            TaskType.CODING: (300, 1200, 500, 2500),
            TaskType.PLANNING: (400, 1500, 600, 2000),
            TaskType.TOOL_USE: (100, 400, 100, 500)
        }

        token_range = token_ranges[task_type]
        input_tokens = int(np.random.uniform(token_range[0], token_range[1]))
        output_tokens = int(np.random.uniform(token_range[2], token_range[3]))

        # Realistic tool calls
        available_tools = tool_mapping.get(task_type, ["generic_tool"])
        num_tools = np.random.poisson(2) + 1  # Average 3 tool calls
        num_tools = min(num_tools, 6)  # Cap at 6

        tool_calls = []
        for _ in range(num_tools):
            tool_success = np.random.random() < 0.95  # 95% tool success rate
            tool_calls.append({
                "tool": np.random.choice(available_tools),
                "duration": np.random.exponential(0.5),
                "success": tool_success,
                "parameters": {"task_id": f"task_{i:03d}"}
            })

        # Realistic attempt patterns
        if success:
            attempts = 1
        else:
            # Failed tasks might have retries
            attempts = np.random.choice([1, 2, 3], p=[0.5, 0.3, 0.2])

        # Generate realistic errors for failed tasks
        errors = []
        if not success:
            error_category = np.random.choice(list(error_messages.keys()))
            error_msg = np.random.choice(error_messages[error_category])
            errors.append(error_msg)

            # Some tasks have multiple errors
            if np.random.random() < 0.3:
                other_category = np.random.choice(list(error_messages.keys()))
                errors.append(np.random.choice(error_messages[other_category]))

        timestamp = datetime.now() - timedelta(
            hours=np.random.randint(0, 72),
            minutes=np.random.randint(0, 60)
        )

        task = TaskResult(
            task_id=f"task_{i:03d}",
            task_type=task_type.value,
            success=success,
            completion_score=float(completion_score),
            accuracy_score=float(accuracy_score),
            execution_time=float(execution_time),
            tokens_used={
                "input": input_tokens,
                "output": output_tokens,
                "total": input_tokens + output_tokens
            },
            tool_calls=tool_calls,
            attempts=attempts,
            errors=errors,
            timestamp=timestamp
        )

        demo_tasks.append(task)

    return demo_tasks


def run_demo():
    """
    Run a comprehensive demonstration of the evaluation system

    Generates 100 diverse tasks across all TaskTypes and demonstrates:
    - Task Completion Rate (TCR) tracking
    - Token usage and cost analysis
    - Latency monitoring
    - Error pattern analysis
    - Retry behavior tracking
    """
    print("\n" + "="*80)
    print("AI AGENT EVALUATION SYSTEM - COMPREHENSIVE DEMO")
    print("="*80 + "\n")

    # Initialize monitor with realistic pricing (OpenAI GPT-4 Turbo rates)
    monitor = PerformanceMonitor(pricing={
        "input": 0.01,   # $10 per 1M tokens
        "output": 0.03   # $30 per 1M tokens
    })

    # Generate and record demo data
    print("📊 Generating comprehensive demo task data...")
    print("   • 100 tasks across 10 TaskTypes")
    print("   • Realistic success/failure patterns")
    print("   • Varied tool usage and token consumption")
    print("   • Time-distributed over 72 hours\n")

    demo_tasks = create_demo_data()

    print(f"📝 Recording {len(demo_tasks)} tasks...\n")

    # Show task type distribution
    from collections import Counter
    task_type_counts = Counter(task.task_type for task in demo_tasks)
    print("Task Type Distribution:")
    for task_type, count in sorted(task_type_counts.items()):
        print(f"   • {task_type}: {count} tasks")
    print()

    # Record all tasks
    for i, task in enumerate(demo_tasks, 1):
        monitor.record_task(task)
        if i % 20 == 0:
            print(f"   ✓ Recorded {i}/{len(demo_tasks)} tasks...")

    print(f"   ✓ All {len(demo_tasks)} tasks recorded!\n")

    # Generate and print comprehensive report
    print("="*80)
    print("EVALUATION REPORT")
    print("="*80 + "\n")

    monitor.print_report()

    # Additional detailed analysis
    print("\n" + "="*80)
    print("DETAILED ANALYSIS")
    print("="*80 + "\n")

    print("📈 Task Completion Rate by Type:")
    tcr_by_type = monitor.tcr_tracker.get_tcr_by_type()
    for task_type, tcr_data in sorted(tcr_by_type.items()):
        print(f"   • {task_type}: {tcr_data.get('tcr', 0):.1f}%")

    print("\n⏱️  Latency Analysis:")
    bottlenecks = monitor.latency_tracker.analyze_bottlenecks()
    if bottlenecks and bottlenecks.get("bottleneck"):
        print(f"   Bottleneck: {bottlenecks['bottleneck']} (avg {bottlenecks.get('bottleneck_avg_time', 0):.3f}s)")
        for comp, avg_time in bottlenecks.get("breakdown_averages", {}).items():
            print(f"   • {comp}: {avg_time:.3f}s")
    else:
        print("   No significant bottlenecks detected")

    print("\n🔄 Failure Pattern Analysis:")
    failure_patterns = monitor.retry_tracker.analyze_failure_patterns()
    if failure_patterns and failure_patterns.get("patterns"):
        for reason, count in list(failure_patterns["patterns"].items())[:5]:
            print(f"   • {reason}: {count} occurrences")
    else:
        print("   No significant failure patterns")

    print("\n💰 Cost Analysis:")
    report = monitor.generate_report()
    tokens = report.efficiency_metrics.get('tokens', {})
    if tokens:
        print(f"   • Total cost: ${tokens.get('total_cost', 0):.4f}")
        print(f"   • Avg cost per task: ${tokens.get('avg_cost_per_task', 0):.4f}")
        print(f"   • Tokens per task (avg): {tokens.get('avg_tokens_per_task', 0):.0f}")

    # Export comprehensive report
    print("\n📁 Exporting results...")
    monitor.export_report("evaluation_report.json", format="json")
    print("   ✓ Saved to: evaluation_report.json")

    monitor.export_report("evaluation_report.csv", format="csv")
    print("   ✓ Saved to: evaluation_report.csv")

    print("\n" + "="*80)
    print("DEMO COMPLETED SUCCESSFULLY!")
    print("="*80 + "\n")

    print("💡 Next steps:")
    print("   1. Review evaluation_report.json for detailed metrics")
    print("   2. Open evaluation_report.csv in spreadsheet software")
    print("   3. Use the monitor object for custom analysis")
    print("   4. Integrate with your own agent workflow\n")

    return monitor


if __name__ == "__main__":
    """
    Demo Mode: Run comprehensive evaluation system demonstration

    This generates 100 realistic test tasks and demonstrates all evaluation features.
    Perfect for:
    - Understanding system capabilities
    - Testing integration
    - Benchmarking performance
    - Learning the API
    """
    # Run comprehensive demo
    monitor = run_demo()

    # Show how to access individual components for custom analysis
    print("="*80)
    print("ADVANCED USAGE EXAMPLES")
    print("="*80 + "\n")

    print("# Access individual tracker components:")
    print("monitor.tcr_tracker        # Task Completion Rate tracking")
    print("monitor.token_tracker      # Token usage and cost analysis")
    print("monitor.latency_tracker    # Execution time monitoring")
    print("monitor.retry_tracker      # Retry and failure analysis")
    print()

    print("# Get specific metrics:")
    print("tcr_by_type = monitor.tcr_tracker.get_tcr_by_type()")
    print("bottlenecks = monitor.latency_tracker.analyze_bottlenecks()")
    print("patterns = monitor.retry_tracker.analyze_failure_patterns()")
    print()

    print("# Generate custom reports:")
    print("report = monitor.generate_report()")
    print("monitor.export_report('custom_report.json', format='json')")
    print()

    print("# Integration example:")
    print("""
from agent_evaluator import PerformanceMonitor, TaskResult, TaskType

# Initialize
monitor = PerformanceMonitor(pricing={'input': 0.01, 'output': 0.03})

# Record your agent's task
task = TaskResult(
    task_id='my_task_001',
    task_type=TaskType.QA.value,
    success=True,
    completion_score=0.95,
    accuracy_score=0.92,
    execution_time=2.3,
    tokens_used={'input': 500, 'output': 300, 'total': 800},
    tool_calls=[],
    attempts=1,
    errors=[],
    timestamp=datetime.now()
)

monitor.record_task(task)
monitor.print_report()
""")
