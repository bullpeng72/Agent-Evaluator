"""
agent_evaluator.quick_eval
==========================
QuickEval — 원스톱 평가 Facade.

PerformanceMonitor 생성, 데코레이터 적용, 결과 저장을 단 몇 줄로 해결한다.

Quick Start::

    from agent_evaluator import QuickEval

    # 1줄로 시작
    eval = QuickEval("results/")

    @eval.qa
    def my_agent(question: str, ground_truth: str = "") -> str:
        return llm.predict(question)

    # 실행
    my_agent("한국의 수도는?", ground_truth="서울")

    # 저장
    eval.save()

    # CI/CD 게이팅
    eval.gate(tcr=85, accuracy=70)
"""
from __future__ import annotations

import functools
import logging
import math
import re
from collections.abc import Mapping
from typing import Any, Callable, Iterator, Sequence, Union

from agent_evaluator.gates.base import evaluate_gate_scores

logger = logging.getLogger(__name__)

__all__ = ["QuickEval", "HarnessEvaluationGate", "CompareResult"]


def _benjamini_hochberg(p_values: Sequence[float | None]) -> list[float | None]:
    """Benjamini-Hochberg FDR(위양성률) 보정 — N-way A/B의 pairwise 비교가 늘어날수록
    "우연히 유의한" 쌍이 늘어나는 다중비교 문제를 보정한다. ``None``(scipy 없음/표본 부족으로
    p-value 계산 불가) 항목은 원래 위치에 ``None``으로 그대로 남긴다 — 계산 가능한 값만
    순위를 매겨 보정한다.

    표준 BH 절차(단조성 보장 — 큰 순위에서 작은 순위로 누적 최솟값을 취함):
    내림차순으로 정렬된 순위 r(=m..1)에 대해 adj[r] = min(adj[r+1], p[r] * m / r).
    R의 ``p.adjust(method="BH")``와 동일한 결과를 낸다(알려진 참조값으로 테스트 검증).
    """
    indexed = [(i, p) for i, p in enumerate(p_values) if p is not None]
    if not indexed:
        return list(p_values)

    m = len(indexed)
    sorted_indexed = sorted(indexed, key=lambda pair: pair[1])
    adjusted = [0.0] * m
    adjusted[m - 1] = min(sorted_indexed[m - 1][1] * m / m, 1.0)
    for rank in range(m - 2, -1, -1):
        r = rank + 1  # 1-indexed 순위
        candidate = sorted_indexed[rank][1] * m / r
        adjusted[rank] = min(adjusted[rank + 1], candidate, 1.0)

    result: list[float | None] = list(p_values)
    for (original_idx, _), q in zip(sorted_indexed, adjusted):
        result[original_idx] = round(q, 6)
    return result


def _msprt_log_likelihood_ratio(theta_hat: float, variance: float, tau: float) -> float:
    """가우시안 혼합 SPRT(mixture Sequential Probability Ratio Test)의 log-우도비.

    Johari, Koomen, Pekelis, Walsh, *"Always Valid Inference: Bringing Sequential
    Analysis to A/B Testing"* (2015/2017)의 정규분포 조합(conjugate) 폐형해를 그대로
    구현한다 — 새 통계 방법을 발명하지 않는다. ``theta_hat ~ N(theta, variance)``(중심극한
    정리 근사 — 표본평균차 등 대부분의 A/B 지표 추정치에 통상 적용되는 가정)이고
    혼합 사전분포 ``theta ~ N(0, tau^2)``일 때, 우도비의 폐형해는:

    ``Λ = sqrt(variance / (variance+tau^2)) * exp(theta_hat^2 * tau^2 /
    (2*variance*(variance+tau^2)))``

    이 함수는 ``log(Λ)``를 반환한다 — ``Λ``는 효과가 클 때 매우 커질 수 있어(overflow),
    로그 스케일로 다루고 최종 p-value 계산에서만 지수화한다.

    ``variance``·``tau``가 정확하다는 전제 하에, ``Λ_n``은 ``H0: theta=0`` 하에서
    기댓값 1인 음이 아닌 마팅게일이다 — Ville's inequality에 의해 "언제 봐도(반복
    확인·peeking 포함) 유효한" p-value를 만드는 근거가 이 성질이다(아래
    ``_always_valid_p_value()`` 참고).
    """
    if variance <= 0 or tau <= 0:
        return 0.0  # Λ=1(중립) — 판정 불가 상태를 나타냄, 호출자가 별도로 감지해야 함
    tau2 = tau * tau
    posterior_var = variance + tau2
    return 0.5 * math.log(variance / posterior_var) + (theta_hat ** 2) * tau2 / (
        2.0 * variance * posterior_var
    )


def _always_valid_p_value(theta_hat: float, variance: float, tau: float) -> float | None:
    """``_msprt_log_likelihood_ratio()``에서 "언제나 유효한"(always-valid) p-value를
    만든다 — ``p = min(1, 1/Λ)``. ``variance``/``tau``가 유효하지 않으면 ``None``.

    **왜 반복 확인(peeking)에도 유효한가**: 고정 표본 크기를 가정하는 일반 t-검정은
    데이터가 쌓이는 도중 여러 번 유의성을 확인하면(peeking) 실제 위양성률이 명목
    α보다 훨씬 커진다(멈출 때를 데이터가 유리해 보이는 시점으로 고르는 최적 정지
    편향). mSPRT는 ``Λ_n``이 H0 하에서 마팅게일이라는 성질 덕에 Ville's maximal
    inequality(``P(∃n: Λ_n ≥ 1/α) ≤ α``)가 성립해, 몇 번을 확인하든(언제 멈추든)
    최종 판정의 위양성률이 α를 넘지 않는다 — 이게 "always valid"의 정확한 의미다.

    ``tau``를 잘못 고르면 통계적 유효성(위양성률 통제)은 그대로 유지되지만 검정력만
    떨어진다(참 효과 스케일과 ``tau``가 안 맞으면 감지가 늦어질 뿐) — 즉 ``tau`` 선택은
    "틀렸을 때 결과가 틀리는" 파라미터가 아니라 "틀렸을 때 덜 민감해지는" 파라미터다.
    """
    if variance <= 0 or tau <= 0:
        return None
    log_lr = _msprt_log_likelihood_ratio(theta_hat, variance, tau)
    if log_lr <= 0:
        return 1.0
    return math.exp(-log_lr)  # log_lr > 0 이므로 결과는 항상 (0, 1) — overflow 없음

# ---------------------------------------------------------------------------
# ANSI helpers (터미널 색상 — 미지원 환경에서는 공백 문자열)
# ---------------------------------------------------------------------------
def _ansi_support() -> bool:
    import os
    import sys
    if os.environ.get("NO_COLOR") is not None:
        return False
    return hasattr(sys.stdout, "isatty") and sys.stdout.isatty() and os.name != "nt"

_USE_COLOR = _ansi_support()
_G  = "\033[32m" if _USE_COLOR else ""   # green
_Y  = "\033[33m" if _USE_COLOR else ""   # yellow
_RD = "\033[31m" if _USE_COLOR else ""   # red
_B  = "\033[1m"  if _USE_COLOR else ""   # bold
_R  = "\033[0m"  if _USE_COLOR else ""   # reset
_D  = "\033[2m"  if _USE_COLOR else ""   # dim
_C  = "\033[36m" if _USE_COLOR else ""   # cyan

_ANSI_RE = re.compile(r"\033\[[0-9;]*m")

def _vlen(s: str) -> int:
    return len(_ANSI_RE.sub("", s))

def _pad_right(s: str, w: int) -> str:
    return s + " " * max(0, w - _vlen(s))

def _pad_left(s: str, w: int) -> str:
    return " " * max(0, w - _vlen(s)) + s


# ---------------------------------------------------------------------------
# CompareResult
# ---------------------------------------------------------------------------

class CompareResult:
    """QuickEval.compare() 반환값.

    ``print(result)`` 시 컬러 비교 테이블을 출력하고,
    ``result["delta"]["tcr"]`` 처럼 기존 dict 접근도 그대로 지원한다.

    Attributes:
        self_name:  첫 번째 eval의 레이블 (기본 "eval_a").
        other_name: 두 번째 eval의 레이블 (기본 "eval_b").
        winner:     "self" | "other" | "tie" — 더 높은 TCR 기준.

    Example::

        result = eval_a.compare(eval_b)
        print(result)                       # 테이블 출력
        result["delta"]["tcr"]              # -32.5
        result.winner                       # 'other'
        result.to_dict()                    # 기존 raw dict
    """

    # (key, 표시명, 단위, 방향)  방향: "high"=높을수록 좋음, "low"=낮을수록 좋음
    _ROWS = [
        ("tcr",              "TCR",            "%",   "high"),
        ("accuracy",         "Accuracy",       "%",   "high"),
        ("quality_avg",      "Quality Avg",    "%",   "high"),
        ("hallucination_rate","Hallucination", "%",   "low"),
        ("p95_latency",      "P95 Latency",    "s",   "low"),
        ("avg_latency",      "Avg Latency",    "s",   "low"),
        ("total_cost_usd",   "Cost",           "USD", "low"),
        ("total_tokens",     "Total Tokens",   "",    "low"),
        ("total_tasks",      "Total Tasks",    "",    ""),
    ]

    def __init__(
        self,
        self_summary: dict[str, Any],
        other_summary: dict[str, Any],
        delta: dict[str, Any],
        self_name: str = "eval_a",
        other_name: str = "eval_b",
    ) -> None:
        self._self   = self_summary
        self._other  = other_summary
        self._delta  = delta
        self.self_name  = self_name
        self.other_name = other_name

    # ------------------------------------------------------------------
    # dict 호환
    # ------------------------------------------------------------------

    def __getitem__(self, key: str) -> Any:
        mapping = {"self": self._self, "other": self._other, "delta": self._delta}
        if key not in mapping:
            raise KeyError(key)
        return mapping[key]

    def __contains__(self, key: object) -> bool:
        return key in ("self", "other", "delta")

    def __iter__(self) -> Iterator[str]:
        return iter(("self", "other", "delta"))

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def to_dict(self) -> dict[str, Any]:
        """기존 raw dict 구조로 반환한다."""
        return {"self": self._self, "other": self._other, "delta": self._delta}

    # ------------------------------------------------------------------
    # winner 판정
    # ------------------------------------------------------------------

    @property
    def winner(self) -> str:
        """TCR 기준 우세한 쪽. "self" | "other" | "tie"."""
        st = self._self.get("tcr", 0.0) or 0.0
        ot = self._other.get("tcr", 0.0) or 0.0
        if st > ot:
            return "self"
        if ot > st:
            return "other"
        return "tie"

    def _winner_label(self) -> str:
        w = self.winner
        if w == "self":
            return self.self_name
        if w == "other":
            return self.other_name
        return "tie"

    # ------------------------------------------------------------------
    # 포맷 헬퍼
    # ------------------------------------------------------------------

    @staticmethod
    def _fmt(val: Any, unit: str) -> str:
        if val is None:
            return "N/A"
        try:
            v = float(val)
        except (TypeError, ValueError):
            return str(val)
        if unit == "%":
            return f"{v:.1f}%"
        if unit == "s":
            return f"{v:.3f}s"
        if unit == "USD":
            return f"${v:.4f}"
        if unit == "":
            return f"{int(v):,}"
        return f"{v:.2f}"

    @staticmethod
    def _fmt_delta(val: Any, unit: str, direction: str) -> str:
        if val is None:
            return "N/A"
        try:
            v = float(val)
        except (TypeError, ValueError):
            return str(val)

        sign = "+" if v > 0 else ""
        if unit == "%":
            raw = f"{sign}{v:.1f}pp"
        elif unit == "s":
            raw = f"{sign}{v:.3f}s"
        elif unit == "USD":
            raw = f"{sign}${v:.4f}"
        else:
            raw = f"{sign}{int(v):,}" if unit == "" else f"{sign}{v:.2f}"

        if direction == "":
            return f"{_D}{raw}{_R}"

        good = (direction == "high" and v > 0) or (direction == "low" and v < 0)
        bad  = (direction == "high" and v < 0) or (direction == "low" and v > 0)
        arrow = " ▲" if v > 0 else (" ▼" if v < 0 else "")
        if good:
            return f"{_G}{raw}{arrow}{_R}"
        if bad:
            return f"{_RD}{raw}{arrow}{_R}"
        return f"{_D}{raw}{_R}"

    # ------------------------------------------------------------------
    # 테이블 렌더링
    # ------------------------------------------------------------------

    def _build_table(self) -> str:
        meta_s = self._self.get("_meta", {})
        meta_o = self._other.get("_meta", {})

        COL_METRIC = 18
        COL_VAL    = 14
        COL_DELTA  = 14
        SEP  = "═" * (COL_METRIC + COL_VAL * 2 + COL_DELTA + 8)
        SEP2 = "─" * (COL_METRIC + COL_VAL * 2 + COL_DELTA + 8)

        lines: list[str] = []
        lines.append(f"  {_B}{SEP}{_R}")
        lines.append(f"  {_B}QuickEval Comparison{_R}")
        lines.append(f"  {SEP}")
        lines.append("")

        # 헤더
        h_metric = _pad_right(f"{_B}Metric{_R}", COL_METRIC)
        h_self   = _pad_right(f"{_B}{self.self_name}{_R}", COL_VAL)
        h_other  = _pad_right(f"{_B}{self.other_name}{_R}", COL_VAL)
        h_delta  = f"{_B}Delta (a−b){_R}"
        lines.append(f"  {h_metric}  {h_self}  {h_other}  {h_delta}")
        lines.append(f"  {SEP2}")

        active_rows = 0
        for key, label, unit, direction in self._ROWS:
            sv = self._self.get(key)
            ov = self._other.get(key)

            # computed 여부 확인
            meta_key = f"{key}_computed"
            s_computed = meta_s.get(meta_key, True)
            o_computed = meta_o.get(meta_key, True)

            # 양쪽 모두 0이고 computed=False이면 스킵
            sv_f = float(sv) if sv is not None else 0.0
            ov_f = float(ov) if ov is not None else 0.0
            if sv_f == 0.0 and ov_f == 0.0 and not s_computed and not o_computed:
                continue

            active_rows += 1
            dv = self._delta.get(key)

            s_fmt = self._fmt(sv, unit)
            o_fmt = self._fmt(ov, unit)
            d_fmt = self._fmt_delta(dv, unit, direction)

            # 승자 강조
            if direction in ("high", "low") and sv is not None and ov is not None:
                if direction == "high":
                    s_better = sv_f > ov_f
                else:
                    s_better = sv_f < ov_f
                o_better = not s_better and sv_f != ov_f

                if s_better:
                    s_fmt = f"{_G}{s_fmt} ✓{_R}"
                elif o_better:
                    o_fmt = f"{_G}{o_fmt} ✓{_R}"

            col_metric = _pad_right(label, COL_METRIC)
            col_s      = _pad_right(s_fmt, COL_VAL)
            col_o      = _pad_right(o_fmt, COL_VAL)
            lines.append(f"  {col_metric}  {col_s}  {col_o}  {d_fmt}")

        lines.append(f"  {SEP}")

        # 승자 배너
        w = self.winner
        winner_label = self._winner_label()
        dtcr  = self._delta.get("tcr", 0.0) or 0.0
        dacc  = self._delta.get("accuracy", 0.0) or 0.0

        if w == "tie":
            lines.append(f"  {_Y}{_B}🤝  Tie  (TCR equal){_R}")
        else:
            tcr_diff  = abs(dtcr)
            acc_diff  = abs(dacc)
            detail_parts = []
            if tcr_diff  > 0: detail_parts.append(f"TCR {tcr_diff:+.1f}pp")
            if acc_diff  > 0: detail_parts.append(f"Accuracy {acc_diff:+.1f}pp")
            detail = ", ".join(detail_parts) if detail_parts else ""
            lines.append(
                f"  {_G}{_B}🏆  {winner_label} wins"
                + (f"  ({detail})" if detail else "")
                + f"{_R}"
            )

        lines.append(f"  {SEP}")
        lines.append("")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # dunder
    # ------------------------------------------------------------------

    def __str__(self) -> str:
        return self._build_table()

    def __repr__(self) -> str:
        return (
            f"CompareResult(winner={self.winner!r}, "
            f"self_tcr={self._self.get('tcr')}, "
            f"other_tcr={self._other.get('tcr')})"
        )


class _QuickEvalBatchShortcut:
    """QuickEval.batch 속성 반환 객체 — @eval.batch / @eval.batch() 모두 지원."""

    def __init__(self, eval_decorator: Any) -> None:
        self._eval = eval_decorator

    def __call__(self, func_or_kwargs: Any = None, **kwargs: Any) -> Any:
        if callable(func_or_kwargs):
            return self._eval.batch()(func_or_kwargs)
        elif func_or_kwargs is None:
            return self._eval.batch(**kwargs)
        else:
            raise TypeError(
                f"_QuickEvalBatchShortcut: expected a callable or keyword arguments, "
                f"got {type(func_or_kwargs).__name__!r}"
            )


class _QuickEvalChatShortcut:
    """QuickEval.chat 속성 반환 객체 — @eval.chat / @eval.chat() 모두 지원."""

    def __init__(self, eval_decorator: Any) -> None:
        self._eval = eval_decorator

    def __call__(self, func_or_kwargs: Any = None, **kwargs: Any) -> Any:
        if callable(func_or_kwargs):
            return self._eval.conversation()(func_or_kwargs)
        elif func_or_kwargs is None:
            return self._eval.conversation(**kwargs)
        else:
            raise TypeError(
                f"_QuickEvalChatShortcut: expected a callable or keyword arguments, "
                f"got {type(func_or_kwargs).__name__!r}"
            )


class QuickEval:
    """원스톱 평가 Facade — PerformanceMonitor + EvalDecorator 를 단순화한 인터페이스.

    Args:
        output_dir: 결과 저장 디렉토리 (기본: ``"results/"``). None이면 PerformanceMonitor가
            자동으로 결과 디렉토리를 감지한다.
        auto_save: True 이면 ``auto_save_interval`` 건마다 자동 저장.
        auto_save_interval: auto_save 주기 (기본: 10).
        auto_save_filename: auto_save 파일명 (기본: ``"quickeval_auto"``).
        alert_rules: 모든 데코레이터에 적용할 :class:`SimpleTaskAlertRule` 리스트.
        flush_every: N 번 호출마다 ``save_to_file()`` 자동 실행 (0 = 비활성).
        flush_filename: flush 저장 파일명 (기본: ``"quickeval_flush"``).
        instructions: :class:`InstructionConfig` — 응답 형식·키워드 준수 추적.
        goal_alignment: :class:`GoalAlignmentConfig` — 목표-도구 정렬 추적.
        plan_tracking: :class:`PlanConfig` — 계획 일관성 추적.
        loop_detection: :class:`LoopDetectionConfig` — 도구 호출 루프 감지.
        scope: :class:`ScopeConfig` — 도구 사용 범위 경계 설정.
        sla: :class:`SLAConfig` — SLA 준수 추적.
        threat_severity: :class:`ThreatSeverityConfig` — 보안 위협 심각도 설정.
        compliance: :class:`ComplianceConfig` — PII·컴플라이언스 위반 추적.
        fault_tolerance: :class:`FaultToleranceConfig` — 장애 내성 추적.
        reproducibility: :class:`ReproducibilityConfig` — 재현성 추적.
        observability: :class:`ObservabilityConfig` — 트레이스 완성도 설정.
        explainability: :class:`ExplainabilityConfig` — 응답 설명 가능성 설정.
        consensus: :class:`ConsensusConfig` — 멀티에이전트 합의 품질 설정.
        **monitor_kwargs: :class:`PerformanceMonitor` 에 전달할 추가 파라미터.

    Examples::

        # 기본 사용
        eval = QuickEval("results/")

        @eval.qa
        def agent(question, ground_truth=""): ...

        @eval.tool_use
        def tool_agent(question, ground_truth=""): ...

        @eval.rag
        def rag_agent(question, context="", ground_truth=""): ...

        eval.save()
        eval.gate(tcr=85)

        # Harness Config 통합
        from agent_evaluator import InstructionConfig, SLAConfig
        eval = QuickEval(
            "results/",
            instructions=InstructionConfig(required_keywords=["result"]),
            sla=SLAConfig(p95_ms=3000),
        )

        @eval.qa
        def my_agent(question, ground_truth=""): ...

        eval.harness_gate(min_group_score=0.7)

        # RAG 특화 (hallucination 자동 활성화)
        eval = QuickEval.for_rag("results/")

        # 보안 특화
        eval = QuickEval.for_security("results/")

        # 자동 저장
        eval = QuickEval("results/", auto_save=True, auto_save_interval=5)
    """

    def __init__(
        self,
        output_dir: str | None = "results/",
        *,
        auto_save: bool = False,
        auto_save_interval: int = 10,
        auto_save_filename: str = "quickeval_auto",
        alert_rules: list[Any] | None = None,
        flush_every: int = 0,
        flush_filename: str = "quickeval_flush",
        # Harness Config 그룹별 파라미터
        instructions: Any | None = None,         # InstructionConfig
        goal_alignment: Any | None = None,        # GoalAlignmentConfig
        plan_tracking: Any | None = None,         # PlanConfig
        loop_detection: Any | None = None,        # LoopDetectionConfig
        scope: Any | None = None,                 # ScopeConfig
        sla: Any | None = None,                   # SLAConfig
        threat_severity: Any | None = None,       # ThreatSeverityConfig
        compliance: Any | None = None,            # ComplianceConfig
        fault_tolerance: Any | None = None,       # FaultToleranceConfig
        reproducibility: Any | None = None,       # ReproducibilityConfig
        observability: Any | None = None,         # ObservabilityConfig
        explainability: Any | None = None,        # ExplainabilityConfig
        consensus: Any | None = None,             # ConsensusConfig
        **monitor_kwargs: Any,
    ) -> None:
        import inspect as _inspect
        import warnings as _warnings

        from agent_evaluator.core.trackers.monitor import PerformanceMonitor
        from agent_evaluator.decorators import EvalDecorator

        # H1: monitor_kwargs 유효성 검사 — 잘못된 파라미터를 조기에 경고
        if monitor_kwargs:
            try:
                _valid_pm_params = (
                    set(_inspect.signature(PerformanceMonitor.__init__).parameters.keys())
                    - {"self"}
                )
                _invalid = set(monitor_kwargs) - _valid_pm_params
                if _invalid:
                    _warnings.warn(
                        f"QuickEval: Unknown parameters passed to PerformanceMonitor "
                        f"(ignored): {sorted(_invalid)}",
                        UserWarning,
                        stacklevel=2,
                    )
                    for _k in _invalid:
                        monitor_kwargs.pop(_k)
            except Exception as _e:
                logger.debug("QuickEval.__init__: monitor_kwargs validation failed (ignored): %s", _e)

        # Harness defaults — None이 아닌 파라미터만 저장
        self._harness_defaults: dict[str, Any] = {
            k: v for k, v in {
                "instructions": instructions,
                "goal_alignment": goal_alignment,
                "plan_tracking": plan_tracking,
                "loop_detection": loop_detection,
                "scope": scope,
                "sla": sla,
                "threat_severity": threat_severity,
                "compliance": compliance,
                "fault_tolerance": fault_tolerance,
                "reproducibility": reproducibility,
                "observability": observability,
                "explainability": explainability,
                "consensus": consensus,
            }.items() if v is not None
        }

        self._monitor = PerformanceMonitor(
            output_dir=output_dir,
            auto_save=auto_save,
            auto_save_interval=auto_save_interval,
            auto_save_filename=auto_save_filename,
            **monitor_kwargs,
        )
        self._eval = EvalDecorator(
            self._monitor,
            alert_rules=alert_rules or [],
            flush_every=flush_every,
        )

        # for_regression_eval()이 채우는 회귀 비교 상태 (기본 인스턴스는 미사용)
        self._baseline_file: str | None = None
        self._regression_threshold: float = 0.05
        self._baseline_summary: dict[str, Any] | None = None

    @classmethod
    def for_rag(cls, output_dir: str = "results/", **kwargs: Any) -> QuickEval:
        """RAG 파이프라인 평가에 최적화된 QuickEval 인스턴스.

        hallucination_detection 이 기본 활성화된다.

        Example::

            eval = QuickEval.for_rag("results/")

            @eval.rag
            def rag_agent(question, context="", ground_truth=""): ...
        """
        kwargs.setdefault("enable_hallucination_detection", True)
        return cls(output_dir, **kwargs)

    @classmethod
    def for_security(cls, output_dir: str = "results/", **kwargs: Any) -> QuickEval:
        """보안 에이전트 평가에 최적화된 QuickEval 인스턴스.

        모든 보안 트래커(InputSanitization, OutputLeakage, ToolAuth 등)가 기본 활성화된다.

        Example::

            eval = QuickEval.for_security("results/")

            @eval.tool_use
            def secure_agent(question, ground_truth=""): ...
        """
        kwargs.setdefault("enable_security_metrics", True)
        return cls(output_dir, **kwargs)

    @classmethod
    def for_regression_eval(
        cls,
        output_dir: str = "results/",
        baseline_file: str | None = None,
        regression_threshold: float = 0.05,
        **kwargs: Any,
    ) -> QuickEval:
        """회귀 평가에 최적화된 QuickEval 인스턴스 (D2 / Y).

        자동 저장 + LLM Judge 를 활성화해 점수 회귀를 바로 감지할 수 있도록 한다.
        ``baseline_file`` 을 지정하면 이전 결과와 비교해 성능 저하를 탐지할 수 있다.

        Args:
            output_dir: 결과 저장 디렉토리.
            baseline_file: baseline JSON 파일 경로 (``save()`` 로 생성한 파일).
            regression_threshold: 기준 대비 하락 비율 임계값 (기본 5%).
            **kwargs: 추가 설정.

        Example::

            eval = QuickEval.for_regression_eval(
                "results/regression/",
                baseline_file="results/baseline.json",
                regression_threshold=0.05,
            )

            @eval.qa
            def agent(question, ground_truth=""): ...

            eval.gate(tcr=90, accuracy=80)
            report = eval.check_regression()
        """
        import json as _json
        import os as _os

        kwargs.setdefault("auto_save", True)
        kwargs.setdefault("auto_save_interval", 5)
        kwargs.setdefault("enable_llm_judge", True)       # D2: LLM Judge로 품질 회귀 즉시 감지
        kwargs.setdefault("enable_hallucination_detection", True)  # D2: hallucination 회귀도 감지
        kwargs.setdefault("enable_quality_evaluation", True)       # D2: 품질 평가 활성화
        instance = cls(output_dir, **kwargs)
        instance._baseline_file = baseline_file
        instance._regression_threshold = regression_threshold

        # baseline 로드
        if baseline_file and _os.path.exists(baseline_file):
            try:
                with open(baseline_file, encoding="utf-8") as _f:
                    instance._baseline_summary = _json.load(_f)
            except Exception as _e:
                logger.debug("for_regression_eval: baseline load failed (ignored): %s", _e)
                instance._baseline_summary = None
        else:
            instance._baseline_summary = None

        return instance

    def check_regression(self) -> dict[str, Any]:
        """현재 지표와 baseline을 비교해 성능 저하 여부를 반환합니다 (Y).

        ``for_regression_eval(baseline_file=...)`` 로 생성한 인스턴스에서 사용한다.

        Returns:
            ``has_baseline``, ``regression_threshold_pct``, ``regressions``, ``any_regression``
            을 포함하는 dict.

        Example::

            eval = QuickEval.for_regression_eval(
                "results/", baseline_file="results/baseline.json"
            )
            # ... 평가 실행 후 ...
            report = eval.check_regression()
            if report["any_regression"]:
                print("Performance regression detected!", report["regressions"])
        """
        if not hasattr(self, "_baseline_summary") or self._baseline_summary is None:
            return {"has_baseline": False}

        current = self.summary()
        threshold = getattr(self, "_regression_threshold", 0.05)
        regressions: dict[str, Any] = {}

        for key in ("tcr", "accuracy", "quality_avg"):
            baseline_val = self._baseline_summary.get(key)
            current_val = current.get(key)
            if baseline_val is not None and current_val is not None:
                try:
                    _b = float(baseline_val)
                    _c = float(current_val)
                    change = (_c - _b) / max(abs(_b), 1e-9)
                    if change < -threshold:
                        regressions[key] = {
                            "baseline": _b,
                            "current": _c,
                            "change_pct": round(change * 100, 2),
                            "regressed": True,
                        }
                except (TypeError, ValueError):
                    pass

        return {
            "has_baseline": True,
            "baseline_file": getattr(self, "_baseline_file", None),
            "regression_threshold_pct": threshold * 100,
            "regressions": regressions,
            "any_regression": bool(regressions),
        }

    @classmethod
    def for_llm_judge(
        cls,
        output_dir: str = "results/",
        model: str | None = None,
        **kwargs: Any,
    ) -> QuickEval:
        """LLM Judge 자동 채점에 최적화된 QuickEval 인스턴스.

        ``openai``/``anthropic``는 코어 의존성이라 추가 설치 불필요 — API 키만 있으면 된다.

        Example::

            eval = QuickEval.for_llm_judge("results/", model="claude-sonnet-4-6")

            @eval.qa
            def agent(question, ground_truth=""): ...
        """
        kwargs.setdefault("enable_llm_judge", True)
        if model is not None:
            kwargs.setdefault("judge_model", model)
        return cls(output_dir, **kwargs)

    @classmethod
    def for_harness(
        cls,
        output_dir: str = "results/",
        *,
        sla_p95: float | None = None,
        reproducibility_runs: int = 3,
        enable_security: bool = True,
        **kwargs: Any,
    ) -> QuickEval:
        """Harness 관점의 완전 평가에 최적화된 QuickEval 인스턴스.

        Goal Achievement · Behavioral Integrity · Reliability · Performance Contract ·
        Security Boundary · Multi-Agent · Observability 7개 그룹을 모두 측정한다.

        Args:
            output_dir: 결과 저장 디렉토리.
            sla_p95: P95 레이턴시 SLA(초). 설정 시 초과 태스크에 경고 기록.
            reproducibility_runs: 재현성 측정용 재실행 횟수 (기본: 3).
            enable_security: 보안 메트릭 활성화 여부 (기본: True).

        Example::

            eval = QuickEval.for_harness("results/", sla_p95=5.0)

            @eval.qa
            def agent(question, ground_truth=""): ...
        """
        if enable_security:
            kwargs.setdefault("enable_security_metrics", True)
        if sla_p95 is not None:
            kwargs.setdefault("sla_p95", sla_p95)
        kwargs.setdefault("_harness_reproducibility_runs", reproducibility_runs)
        return cls(output_dir, **kwargs)

    @classmethod
    def for_production(
        cls,
        output_dir: str = "results/",
        *,
        sla_p95: float = 5.0,
        reproducibility_runs: int = 3,
        judge_model: str | None = None,
        **kwargs: Any,
    ) -> QuickEval:
        """프로덕션 배포 전 종합 평가에 최적화된 QuickEval 인스턴스.

        SLA · 재현성 · 보안 · LLM Judge 모두 활성화한다.

        Args:
            output_dir: 결과 저장 디렉토리.
            sla_p95: P95 레이턴시 SLA(초, 기본: 5.0).
            reproducibility_runs: 재현성 측정용 재실행 횟수 (기본: 3).
            judge_model: LLM Judge 모델명. None이면 API 키 기반 자동 결정.

        Example::

            eval = QuickEval.for_production("results/", sla_p95=3.0)

            @eval.qa
            def agent(question, ground_truth=""): ...

            eval.gate(tcr=90, accuracy=80)  # CI/CD 게이팅
        """
        kwargs.setdefault("enable_security_metrics", True)
        kwargs.setdefault("enable_llm_judge", True)
        if judge_model is not None:
            kwargs.setdefault("judge_model", judge_model)
        kwargs.setdefault("sla_p95", sla_p95)
        kwargs.setdefault("_harness_reproducibility_runs", reproducibility_runs)
        return cls(output_dir, **kwargs)

    # ------------------------------------------------------------------
    # 프리셋 팩토리 — list_presets() / from_preset()
    # ------------------------------------------------------------------

    @classmethod
    def list_presets(cls) -> list[str]:
        """사용 가능한 QuickEval 팩토리 프리셋 목록을 반환합니다.

        Returns:
            사용 가능한 프리셋 이름 리스트.

        Example::

            >>> QuickEval.list_presets()
            ['default', 'rag', 'security', 'llm_judge', 'regression_eval']
        """
        return ["default", "rag", "security", "llm_judge", "regression_eval"]

    @classmethod
    def from_preset(
        cls,
        preset_name: str,
        output_dir: str | None = "results/",
        **kwargs: Any,
    ) -> QuickEval:
        """프리셋 이름으로 QuickEval 인스턴스를 생성합니다.

        Args:
            preset_name: ``'default'``, ``'rag'``, ``'security'``, ``'llm_judge'``,
                ``'regression_eval'`` 중 하나.
            output_dir: 결과 저장 디렉토리.
            **kwargs: 추가 설정 (팩토리 메서드에 전달).

        Returns:
            설정이 적용된 QuickEval 인스턴스.

        Raises:
            ValueError: 알 수 없는 ``preset_name`` 인 경우.

        Example::

            eval = QuickEval.from_preset("rag", "results/")
            eval = QuickEval.from_preset("security", "results/", model="claude-sonnet-4-6")
        """
        _preset_map: dict[str, Any] = {
            "default": cls,
            "rag": cls.for_rag,
            "security": cls.for_security,
            "llm_judge": cls.for_llm_judge,
            "regression_eval": cls.for_regression_eval,
        }
        factory = _preset_map.get(preset_name)
        if factory is None:
            valid = list(_preset_map.keys())
            raise ValueError(
                f"Unknown preset '{preset_name}'. "
                f"Available presets: {valid}\n"
                f"e.g.: QuickEval.from_preset('rag', 'results/')"
            )
        if factory is cls:
            return cls(output_dir, **kwargs)
        return factory(output_dir, **kwargs)

    # ------------------------------------------------------------------
    # monitor / eval 접근
    # ------------------------------------------------------------------

    @property
    def monitor(self) -> Any:
        """내부 :class:`PerformanceMonitor` 인스턴스."""
        return self._monitor

    @property
    def eval(self) -> Any:
        """내부 :class:`EvalDecorator` 인스턴스."""
        return self._eval

    # ------------------------------------------------------------------
    # __getattr__ 위임 — 단축 속성을 EvalDecorator로 위임
    # ------------------------------------------------------------------

    # EvalDecorator에 위임할 속성 목록.
    # EvalDecorator가 _ShortcutCallable 프로퍼티로 제공하는 task_type 단축키 + 유틸리티 메서드.
    # NOTE: batch / chat 은 EvalDecorator에 no-paren property가 없으므로 아래에 직접 정의.
    _DELEGATED_ATTRS: frozenset = frozenset({
        # task_type 단축 속성 (_ShortcutCallable 반환)
        "qa", "tool_use", "rag", "code", "reasoning",
        "planning", "data_analysis", "creative",
        "multi_agent", "secure", "streaming",
        # EvalDecorator 유틸리티 메서드
        "context", "update_defaults", "inspect", "get_config",
    })

    def __getattr__(self, name: str) -> Any:
        """미등록 속성을 내부 EvalDecorator로 위임한다.

        ``qa``, ``rag`` 등의 단축 속성과 ``update_defaults`` 같은 유틸리티를
        QuickEval에서 그대로 사용할 수 있도록 EvalDecorator에 전달한다.

        Raises:
            AttributeError: ``_DELEGATED_ATTRS`` 에 없는 이름이거나 EvalDecorator에도
                없는 경우.
        """
        # __init__ 완료 전 (_eval 미존재) 또는 내부 속성 접근 시 무한 재귀 방지
        if name.startswith("_"):
            raise AttributeError(f"'QuickEval' object has no attribute {name!r}")
        try:
            eval_dec = object.__getattribute__(self, "_eval")
        except AttributeError:
            raise AttributeError(f"'QuickEval' object has no attribute {name!r}")
        if name in self._DELEGATED_ATTRS:
            return getattr(eval_dec, name)
        raise AttributeError(f"'QuickEval' object has no attribute {name!r}")

    # ------------------------------------------------------------------
    # 단축 데코레이터 속성 — batch / chat (no-paren 지원)
    # NOTE: EvalDecorator.batch / .conversation 은 메서드(callable)이므로
    #       @eval.batch (괄호 없음) 패턴을 지원하려면 별도 프로퍼티 필요.
    # ------------------------------------------------------------------

    @property
    def batch(self) -> _QuickEvalBatchShortcut:
        """배치 처리 평가 데코레이터 (``batch_eval``).

        Usage::

            @eval.batch
            def batch_agent(questions, ground_truths=None): ...

            @eval.batch(task_type="tool_use")
            def batch_agent(questions, ground_truths=None): ...
        """
        return _QuickEvalBatchShortcut(self._eval)

    @property
    def chat(self) -> _QuickEvalChatShortcut:
        """멀티턴 대화 평가 데코레이터 (``conversation_eval``).

        Usage::

            @eval.chat
            def chatbot(question, session_id="default"): ...

            @eval.chat(max_turns=10)
            def chatbot(question, session_id="default"): ...
        """
        return _QuickEvalChatShortcut(self._eval)

    @property
    def security(self) -> Any:
        """보안 평가 단축 데코레이터 (``EvalDecorator.secure`` 별칭).

        ``security_mode=True`` 로 자동 설정된다.
        ``QuickEval.for_security()`` 로 생성한 인스턴스와 함께 사용하면 보안 지표가
        활성화된다.

        Usage::

            eval = QuickEval.for_security("results/")

            @eval.security
            def secure_agent(question, ground_truth=""): ...
        """
        # EvalDecorator에서는 'secure'라는 이름으로 등록되어 있음
        # QuickEval은 하위 호환성을 위해 'security' 별칭으로 노출
        return self._eval.secure

    # ------------------------------------------------------------------
    # 직접 호출 — @eval(task_type="qa") 형태
    # ------------------------------------------------------------------

    def __call__(self, task_type: Any = "qa", **kwargs: Any) -> Callable:
        """``@eval(task_type=...)`` 형태로 데코레이터를 직접 생성한다.

        Harness defaults (``instructions``, ``sla`` 등)가 설정된 경우 자동으로 병합된다.
        kwargs로 직접 전달한 파라미터가 harness defaults보다 우선한다.

        Usage::

            @eval(task_type="qa", score_fn=my_fn)
            def agent(question, ground_truth=""): ...
        """
        # harness defaults와 kwargs 병합 (kwargs가 우선)
        # __new__ 후 __init__ 미호출 시 방어 처리
        harness_defaults: dict[str, Any] = getattr(self, "_harness_defaults", {})
        merged: dict[str, Any] = {**harness_defaults, **kwargs}
        return self._eval(task_type=task_type, **merged)

    def with_retry(self, task_type: Any = "qa", **kwargs: Any) -> Callable:
        """재시도 내장 데코레이터 (``agent_eval_with_retry``).

        Usage::

            @eval.with_retry(task_type="qa", max_retries=3, delay=1.0, backoff=2.0, jitter=True)
            def fragile_agent(question, ground_truth=""): ...
        """
        return self._eval.with_retry(task_type=task_type, **kwargs)

    # ------------------------------------------------------------------
    # 결과 저장 / 보고
    # ------------------------------------------------------------------

    def save(self, filename: str = "quickeval", baseline_path: str | None = None) -> str:
        """평가 결과를 JSON + HTML 로 저장.

        Args:
            filename: 저장할 파일명 (확장자 없이). 기본 ``"quickeval"``.
            baseline_path: (선택) 비교 기준 결과 JSON 경로 — 주어지면 저장되는
                HTML의 Gate RCA 진단 섹션이 회귀 기반 감지로 동작한다
                (``PerformanceMonitor.save_to_file(baseline_path=...)``와 동일).

        Returns:
            저장된 JSON 파일 경로.

        Example::

            eval.save()                  # quickeval.json, quickeval.html
            eval.save("my_results")      # my_results.json, my_results.html
            eval.save("v2", baseline_path="results/v1.json")  # 회귀 기반 진단 포함
        """
        return self._monitor.save_to_file(filename, baseline_path=baseline_path)

    def report(self) -> Any:
        """EvaluationReport 객체를 반환.

        Example::

            report = eval.report()
            print(f"TCR: {report.task_completion_rate:.1f}%")
        """
        return self._monitor.generate_report()

    def gate(
        self,
        tcr: float | None = None,
        accuracy: float | None = None,
        config_file: str | None = None,
        dry_run: bool = False,
        # C: 고급 지표 임계값
        token_efficiency_min: float | None = None,
        tool_f1_min: float | None = None,
        coordination_success_rate_min: float | None = None,
        # Harness Gate A~G 점수 기반 판정
        gate_min: float | None = None,
        gate_thresholds: dict[str, float] | None = None,
        required_gates: list[str] | None = None,
        fail_on_gate_warn: bool = False,
        **thresholds: float,
    ) -> Union[bool, dict[str, Any]]:
        """CI/CD 품질 게이팅 — 임계값 미달 시 ``SystemExit`` 발생.

        Args:
            tcr: Task Completion Rate 최소값 (0–100).
            accuracy: Accuracy 최소값 (0–100).
            config_file: JSON 파일 경로.  ``{"tcr": 85, "accuracy": 70, "latency_p95": 5.0}``
                형태의 임계값을 읽는다.  직접 지정한 파라미터가 파일 값보다 우선한다.
            dry_run: ``True`` 이면 ``sys.exit()`` 를 호출하지 않고 결과를 dict 로 반환한다.
                ``{"passed": bool, "results": {...}, "gate_results": {...}}`` 형식.
            gate_min: 모든 Harness Gate(A~G)에 적용할 최소 점수 (0.0–1.0).
                ``gate_thresholds`` 에 없는 Gate의 기본 임계값으로도 사용된다.
            gate_thresholds: Gate별 개별 최소 점수 dict.
                예: ``{"A": 0.8, "D": 0.9, "E": 0.95}``.
                지정된 Gate만 검사하며 ``gate_min`` 보다 우선 적용된다.
            required_gates: 검사 대상 Gate 목록. 미지정 시 데이터가 있는 Gate 전체.
                예: ``["A", "D", "E"]``.
            fail_on_gate_warn: ``True`` 이면 Gate 상태가 ``"warn"`` 이어도 실패로 처리.
            **thresholds: 추가 임계값 (``latency_p95=5.0`` 등).

        Returns:
            ``dry_run=False`` (기본): 모든 임계값을 충족하면 ``True``.
            ``dry_run=True``: 검사 결과 dict.

        Raises:
            SystemExit: 임계값 미달 시 (``dry_run=False`` 일 때만).

        Example::

            eval.gate(tcr=85, accuracy=70)
            eval.gate(config_file=".thresholds.json")               # 파일에서 임계값 로드
            eval.gate(config_file=".thresholds.json", tcr=90)       # 파일 tcr을 90으로 override
            result = eval.gate(tcr=85, accuracy=70, dry_run=True)   # 종료 없이 결과 확인
            eval.gate(gate_min=0.7, gate_thresholds={"D": 0.9})     # Gate D는 0.9, 나머지는 0.7
            eval.gate(gate_thresholds={"A": 0.8}, required_gates=["A", "D"])  # A·D만 검사
        """
        import json
        import sys

        # config_file에서 임계값 로드 (직접 지정한 파라미터 값이 우선)
        if config_file is not None:
            try:
                with open(config_file, encoding="utf-8") as _f:
                    _cfg: dict[str, Any] = json.load(_f)
                if tcr is None and "tcr" in _cfg:
                    tcr = float(_cfg["tcr"])
                if accuracy is None and "accuracy" in _cfg:
                    accuracy = float(_cfg["accuracy"])
                for _k, _v in _cfg.items():
                    if _k not in ("tcr", "accuracy") and _k not in thresholds:
                        thresholds[_k] = float(_v)
            except Exception as _e:
                logger.warning("gate config_file load failed (ignored): %s", _e)

        report = self._monitor.generate_report()
        failures: list[str] = []
        # dry_run 모드 전용: 각 지표별 상세 결과 수집
        dry_run_results: dict[str, Any] = {}

        if tcr is not None:
            actual_tcr = float(
                (report.accuracy_metrics or {}).get("tcr", {}).get("tcr", 0.0)
            )
            _passed_tcr = actual_tcr >= tcr
            dry_run_results["tcr"] = {
                "current": actual_tcr,
                "threshold": tcr,
                "passed": _passed_tcr,
            }
            if not _passed_tcr:
                failures.append(f"TCR {actual_tcr:.1f}% < required {tcr}%")

        if accuracy is not None:
            actual_acc = float(
                (report.accuracy_metrics or {})
                .get("accuracy_scores", {})
                .get("overall_accuracy", 0.0)
            )
            _passed_acc = actual_acc >= accuracy
            dry_run_results["accuracy"] = {
                "current": actual_acc,
                "threshold": accuracy,
                "passed": _passed_acc,
            }
            if not _passed_acc:
                failures.append(f"Accuracy {actual_acc:.1f}% < required {accuracy}%")

        if "latency_p95" in thresholds:
            p95 = float(
                (report.efficiency_metrics or {}).get("latency", {}).get("p95", 0.0)
            )
            req = thresholds["latency_p95"]
            _passed_lat = p95 <= req
            dry_run_results["latency_p95"] = {
                "current": p95,
                "threshold": req,
                "passed": _passed_lat,
            }
            if not _passed_lat:
                failures.append(f"P95 latency {p95:.2f}s > allowed {req}s")

        # A7: quality / hallucination 임계값 지원
        if "quality" in thresholds:
            # H2: quality 트래커가 비활성화된 경우 경고
            _quality_enabled = getattr(self._monitor, "_enable_quality", True)
            if not _quality_enabled:
                import warnings as _w
                _w.warn(
                    "QuickEval.gate(quality=...): quality tracking is disabled, "
                    "actual value is 0.0. Check your PerformanceMonitor configuration.",
                    UserWarning,
                    stacklevel=2,
                )
            _s = self.summary()
            actual_q = _s.get("quality_avg", 0.0)
            req_q = thresholds["quality"]
            _passed_q = actual_q >= req_q
            dry_run_results["quality"] = {
                "current": actual_q,
                "threshold": req_q,
                "passed": _passed_q,
            }
            if not _passed_q:
                failures.append(f"Quality {actual_q:.1f} < required {req_q}")

        if "hallucination" in thresholds:
            # H2: hallucination 트래커가 비활성화된 경우 경고
            _hall_enabled = getattr(self._monitor, "_enable_hallucination_detection", False)
            if not _hall_enabled:
                import warnings as _w
                _w.warn(
                    "QuickEval.gate(hallucination=...): hallucination detection is disabled, "
                    "actual value is 0.0. Use QuickEval.for_rag() or "
                    "enable_hallucination_detection=True.",
                    UserWarning,
                    stacklevel=2,
                )
            _s = self.summary()
            actual_h = _s.get("hallucination_rate", 0.0)
            req_h = thresholds["hallucination"]
            _passed_h = actual_h <= req_h
            dry_run_results["hallucination"] = {
                "current": actual_h,
                "threshold": req_h,
                "passed": _passed_h,
            }
            if not _passed_h:
                failures.append(f"Hallucination rate {actual_h:.1f}% > allowed {req_h}%")

        # C: token_efficiency — 태스크당 평균 토큰 수 (상한, 낮을수록 좋음)
        if token_efficiency_min is not None:
            tasks = list(self._monitor.tasks)
            _tokens_total = 0
            for _t in tasks:
                _tu = _t.tokens_used
                if isinstance(_tu, int):
                    _tokens_total += _tu
                elif isinstance(_tu, dict):
                    _tokens_total += _tu.get("total", _tu.get("input", 0) + _tu.get("output", 0))
            _avg_tokens = _tokens_total / max(1, len(tasks))
            _token_pass = _avg_tokens <= token_efficiency_min
            dry_run_results["token_efficiency"] = {
                "current": round(_avg_tokens, 1),
                "threshold": token_efficiency_min,
                "passed": _token_pass,
            }
            if not _token_pass:
                failures.append(
                    f"Avg tokens {_avg_tokens:.1f} > allowed {token_efficiency_min}"
                )

        # C: tool_f1 — 도구 선택 F1 최소값
        if tool_f1_min is not None:
            try:
                _tool_sel = getattr(self._monitor, "_tool_selection_tracker", None)
                if _tool_sel is not None and hasattr(_tool_sel, "get_summary"):
                    _f1 = float(
                        (_tool_sel.get_summary() or {}).get("overall_f1", 0.0) or 0.0
                    )
                else:
                    _f1 = float(
                        (report.efficiency_metrics or {})
                        .get("tool_selection", {})
                        .get("overall_f1", 0.0)
                        or 0.0
                    )
            except Exception as _e:
                logger.debug("gate: tool_f1 lookup failed, using 0.0: %s", _e)
                _f1 = 0.0
            _tool_pass = _f1 >= tool_f1_min
            dry_run_results["tool_f1"] = {
                "current": round(_f1, 4),
                "threshold": tool_f1_min,
                "passed": _tool_pass,
            }
            if not _tool_pass:
                failures.append(f"Tool F1 {_f1:.4f} < required {tool_f1_min}")

        # C: coordination_success_rate — 에이전트 협력 성공률
        if coordination_success_rate_min is not None:
            try:
                _coord = getattr(self._monitor, "_coordination_tracker", None)
                if _coord is not None and hasattr(_coord, "get_summary"):
                    _csr = float(
                        (_coord.get_summary() or {}).get("success_rate", 0.0) or 0.0
                    )
                else:
                    _csr = float(
                        (report.efficiency_metrics or {})
                        .get("coordination", {})
                        .get("success_rate", 0.0)
                        or 0.0
                    )
            except Exception as _e:
                logger.debug("gate: coordination_success_rate lookup failed, using 0.0: %s", _e)
                _csr = 0.0
            _coord_pass = _csr >= coordination_success_rate_min
            dry_run_results["coordination_success_rate"] = {
                "current": round(_csr, 4),
                "threshold": coordination_success_rate_min,
                "passed": _coord_pass,
            }
            if not _coord_pass:
                failures.append(
                    f"Coordination success rate {_csr:.4f} < required {coordination_success_rate_min}"
                )

        # Harness Gate A~G 점수 기반 판정
        # 구조변경③(3경로 완전 통합): gates/base.py의 evaluate_gate_scores()가 이 루프의
        # 단일 정본 — HarnessEvaluationGate.evaluate()/cli/gate.py와 동일 함수를 호출한다.
        gate_run_results: dict[str, Any] = {}
        if gate_min is not None or gate_thresholds:
            d = report.to_dict() if hasattr(report, "to_dict") else {}
            harness = (d.get("extra_metrics") or {}).get("harness_groups", {})
            _required_ids = [g.upper() for g in required_gates] if required_gates else list("ABCDEFG")
            _all_results = evaluate_gate_scores(
                harness, gate_ids=_required_ids, thresholds=gate_thresholds,
                default_threshold=gate_min, fail_on_warn=fail_on_gate_warn,
            )
            for gate_id, _r in _all_results.items():
                if _r.get("not_measured"):
                    continue  # 기존 동작: score=None인 Gate는 조용히 건너뜀(실패 아님)
                gate_run_results[gate_id] = _r
                if not _r["passed"]:
                    status = _r["status"]
                    failures.append(
                        f"Gate {gate_id} score {_r['score']:.3f} < required {_r['threshold']:.3f}"
                        + (f" (status={status})" if fail_on_gate_warn and status == "warn" else "")
                    )

        if dry_run:
            result: dict[str, Any] = {
                "passed": len(failures) == 0,
                "results": dry_run_results,
            }
            if gate_run_results:
                result["gate_results"] = gate_run_results
            return result

        if failures:
            msg = "QuickEval quality gate failed:\n" + "\n".join(f"  - {f}" for f in failures)
            print(msg, file=sys.stderr)
            sys.exit(1)

        return True

    def generate_gate_config(self, filepath: str = "gate_config.json") -> dict:
        """현재 지표를 기반으로 gate() 임계값 설정 파일을 생성한다 (E3).

        기존 평가 결과에서 현실적인 임계값을 자동으로 제안하며, JSON 파일로 저장한다.
        생성된 파일은 ``gate(config_file="gate_config.json")`` 으로 바로 사용 가능하다.

        Args:
            filepath: 저장할 JSON 파일 경로 (기본: "gate_config.json").

        Returns:
            생성된 임계값 dict. ``{"tcr": float, "accuracy": float, ...}`` 형식.

        Example::

            qe = QuickEval("results/")
            # ... 평가 실행 ...
            qe.generate_gate_config("my_thresholds.json")
            # 다음 번 CI에서:
            qe.gate(config_file="my_thresholds.json")
        """
        import json as _json
        import os as _os

        summary = self.summary()
        # 현재 지표에서 약간 여유있는 임계값 제안 (현재값의 95%)
        _tcr = summary.get("tcr", 0.0)
        _acc = summary.get("accuracy", 0.0)
        config = {
            "tcr": round(max(0.0, _tcr * 0.95), 1),
            "accuracy": round(max(0.0, _acc * 0.95), 1),
            "quality": None,      # quality 트래킹 활성화 시 수동으로 설정
            "hallucination": None,  # hallucination 트래킹 활성화 시 수동으로 설정
        }
        _dir = _os.path.dirname(_os.path.abspath(filepath))
        _os.makedirs(_dir, exist_ok=True)
        with open(filepath, "w", encoding="utf-8") as _f:
            _json.dump(config, _f, indent=2, ensure_ascii=False)
        return config

    def summary(self) -> dict[str, Any]:
        """주요 지표 요약 딕셔너리를 반환 (A6: 확장).

        Returns:
            tcr, accuracy, total_tasks, avg_latency, p95_latency,
            total_cost_usd, quality_avg, hallucination_rate, total_tokens

        Example::

            s = eval.summary()
            print(f"TCR: {s['tcr']:.1f}%, P95: {s['p95_latency']:.2f}s")
        """
        report = self._monitor.generate_report()
        acc_m = report.accuracy_metrics or {}
        eff_m = report.efficiency_metrics or {}
        # quality_avg (0–100 scale)
        quality_avg = 0.0
        try:
            quality_avg = float(
                acc_m.get("quality", {}).get("avg_score", 0.0) or
                acc_m.get("response_quality", {}).get("avg_score", 0.0)
            ) * 20  # 0–5 → 0–100
        except (TypeError, ValueError):
            pass
        # hallucination rate
        hallucination_rate = 0.0
        try:
            h = acc_m.get("hallucination", {})
            tot = int(h.get("total_evaluated", 0) or 0)
            flagged = int(h.get("total_flagged", 0) or 0)
            if tot > 0:
                hallucination_rate = round(flagged / tot * 100, 2)
        except (TypeError, ValueError, ZeroDivisionError):
            pass
        # total cost
        total_cost_usd = 0.0
        try:
            total_cost_usd = float(eff_m.get("tokens", {}).get("total_cost_usd", 0.0) or 0.0)
        except (TypeError, ValueError):
            pass
        # V: 각 필드의 computed 여부 (트래커 활성화 상태 반영)
        _hall_enabled = getattr(self._monitor, "_enable_hallucination_detection", False)
        _quality_enabled = getattr(self._monitor, "_enable_quality", True)
        # cost는 TokenEconomyTracker가 항상 활성
        # latency는 LatencyTracker가 항상 활성
        _meta: dict[str, Any] = {
            "tcr_computed": report.total_tasks > 0,
            "accuracy_computed": report.total_tasks > 0,
            "quality_avg_computed": bool(_quality_enabled) and quality_avg > 0.0,
            "hallucination_rate_computed": bool(_hall_enabled),
            "p95_latency_computed": report.total_tasks > 0,
            "total_cost_usd_computed": total_cost_usd > 0.0,
        }

        return {
            "tcr": float(acc_m.get("tcr", {}).get("tcr", 0.0)),
            "accuracy": float(acc_m.get("accuracy_scores", {}).get("overall_accuracy", 0.0)),
            "total_tasks": report.total_tasks,
            "avg_latency": float(eff_m.get("latency", {}).get("mean", 0.0)),
            "p95_latency": float(eff_m.get("latency", {}).get("p95", 0.0)),
            "total_cost_usd": total_cost_usd,
            "quality_avg": quality_avg,
            "hallucination_rate": hallucination_rate,
            "total_tokens": int(eff_m.get("tokens", {}).get("total_tokens", 0)),
            "_meta": _meta,  # V: 계산 가능 여부 메타데이터
        }

    def compare(
        self,
        other: QuickEval,
        self_name: str = "eval_a",
        other_name: str = "eval_b",
    ) -> CompareResult:
        """두 QuickEval 인스턴스의 주요 지표를 비교한다 (D1).

        Args:
            other:      비교 대상 :class:`QuickEval` 인스턴스.
            self_name:  이 인스턴스의 표시 레이블 (기본 "eval_a").
            other_name: other 인스턴스의 표시 레이블 (기본 "eval_b").

        Returns:
            :class:`CompareResult` — ``print()`` 시 비교 테이블을 출력한다.
            기존 dict 접근(``result["delta"]["tcr"]``)도 그대로 동작한다.

        Example::

            result = eval_a.compare(eval_b, self_name="v1", other_name="v2")
            print(result)                    # 컬러 비교 테이블
            result["delta"]["tcr"]           # -32.5
            result.winner                    # 'other'
            result.to_dict()                 # 기존 raw dict
        """
        s = self.summary()
        o = other.summary()
        delta: dict[str, Any] = {}
        for key in ("tcr", "accuracy", "avg_latency", "total_tokens", "total_tasks",
                    "quality_avg", "hallucination_rate", "p95_latency", "total_cost_usd"):
            sv = s.get(key, 0.0)
            ov = o.get(key, 0.0)
            try:
                delta[key] = round(float(sv) - float(ov), 4)
            except (TypeError, ValueError):
                delta[key] = None

        return CompareResult(s, o, delta, self_name=self_name, other_name=other_name)

    # -----------------------------------------------------------------------
    # E1-E6: v0.7.9 신규 QuickEval 메서드
    # -----------------------------------------------------------------------

    @classmethod
    def from_config(cls, config_file: str) -> QuickEval:
        """YAML 또는 JSON 설정 파일에서 QuickEval 인스턴스를 생성한다 (E1).

        설정 파일 형식::

            output_dir: results/
            enable_hallucination: true
            enable_security: false
            model: claude-sonnet-4-6
            auto_save: true
            auto_save_interval: 20

        Args:
            config_file: YAML 또는 JSON 파일 경로.

        Returns:
            설정값으로 초기화된 QuickEval 인스턴스.
        """
        import json as _json
        import os as _os

        config: dict[str, Any] = {}
        if not _os.path.exists(config_file):
            raise FileNotFoundError(f"Config file not found: {config_file}")

        if config_file.endswith((".yaml", ".yml")):
            try:
                import yaml as _yaml  # type: ignore
                with open(config_file, encoding="utf-8") as _f:
                    config = _yaml.safe_load(_f) or {}
            except ImportError:
                # YAML 없으면 JSON fallback 시도
                with open(config_file, encoding="utf-8") as _f:
                    config = _json.load(_f)
        else:
            with open(config_file, encoding="utf-8") as _f:
                config = _json.load(_f)

        return cls(
            output_dir=config.get("output_dir", "results/"),
            # PerformanceMonitor kwargs — passed via **monitor_kwargs
            enable_hallucination_detection=config.get("enable_hallucination", False),
            enable_security_metrics=config.get("enable_security", False),
            auto_save=config.get("auto_save", False),
            auto_save_interval=int(config.get("auto_save_interval", 10)),
        )

    def export_to_dataframe(
        self,
        include_fields: list[str] | None = None,
    ) -> Any:
        """모든 태스크를 pandas DataFrame으로 내보낸다 (E2).

        ``self.monitor.export_to_dataframe()`` 의 편의 래퍼.

        Args:
            include_fields: task.extra에서 추가로 포함할 키 목록.

        Returns:
            pandas DataFrame.

        Raises:
            RuntimeError: 기록된 태스크가 없는 경우.
        """
        if self._monitor.task_count == 0:
            raise RuntimeError("No tasks recorded. Run an evaluation first.")
        return self._monitor.export_to_dataframe(include_fields=include_fields)

    def replay(self, results_file: str) -> QuickEval:
        """저장된 결과 파일에서 TaskResult를 재로드한다 (E3).

        이전 평가 결과를 현재 모니터에 다시 기록해 지표를 재계산하거나
        결과를 병합할 때 유용하다.

        Args:
            results_file: save_to_file()로 생성된 JSON 파일 경로.

        Returns:
            ``self`` — 메서드 체이닝 지원.
        """
        import json as _json
        with open(results_file, encoding="utf-8") as _f:
            data = _json.load(_f)
        tasks_data = data.get("task_results", data.get("tasks", []))
        from .core.trackers.base import TaskResult
        for td in tasks_data:
            try:
                tr = TaskResult.from_dict(td)
                self._monitor.record_task(tr)
            except Exception as _e:
                logger.debug("replay: TaskResult load failed (ignored): %s", _e)
        logger.info("replay: %d tasks loaded (%s)", len(tasks_data), results_file)
        return self

    def _ab_metric_scores(self, tasks: list, metric: str) -> list[float]:
        """A/B 비교용 지표 값 추출 — ``metric``이 ``TaskResult`` 속성이면 그걸,
        아니면 ``task.extra[metric]``을 본다(있으면 float 변환, 없으면 스킵)."""
        vals: list[float] = []
        for t in tasks:
            if hasattr(t, metric):
                v = getattr(t, metric, None)
            else:
                v = (getattr(t, "extra", None) or {}).get(metric)
            if v is None:
                continue
            try:
                vals.append(float(v))
            except (TypeError, ValueError):
                continue
        return vals

    def ab_test(
        self,
        other: QuickEval,
        *,
        metric: str = "accuracy_score",
        guardrails: list[dict[str, Any]] | None = None,
        min_recommended_samples: int = 30,
    ) -> dict[str, Any]:
        """두 QuickEval 인스턴스를 지표 하나 기준으로 통계적으로 비교한다 (E4, Phase 4 확장).

        t-검정(Welch's, 등분산 가정 없음)으로 두 에이전트의 지표 차이가 통계적으로
        유의미한지 검증한다. 기본 지표는 이전 버전과 동일하게 ``accuracy_score``다
        (하위호환 — ``metric`` 생략 시 반환 shape·값이 이전과 100% 동일).

        Args:
            other: 비교할 다른 QuickEval 인스턴스.
            metric: 비교할 지표명. ``TaskResult``의 속성(예: ``"accuracy_score"``·
                ``"execution_time"``)이거나 ``task.extra``의 키(예: 커스텀 비용 지표).
            guardrails: Guardrail Metric 선언(OEC 개념, Kohavi et al. *Trustworthy
                Online Controlled Experiments* Ch.21) — ``metric``(주 지표)이 유의하게
                개선돼도, 여기 선언한 지표가 허용 범위를 넘으면 전체 판정이 실패한다.
                각 항목: ``{"metric": str, "direction": "higher_is_better"|"lower_is_better",
                "max_regression": float}``. ``direction``은 필수(암묵적 기본값을 두면
                방향을 잘못 짐작해 판정이 반대로 나올 위험이 있어 명시를 강제한다).
            min_recommended_samples: 이 미만이면 ``sample_size_warning`` 필드에
                경고를 담는다(검정 자체는 그대로 진행 — 표본이 적다는 사실만 알린다).

        Returns:
            ``{"self_mean", "other_mean", "delta", "better", "t_statistic", "p_value",
            "significant", "effect_size_cohens_d", "sample_sizes", "sample_size_warning",
            "guardrail_results", "guardrails_passed", "metric"}``.
        """
        self_scores = self._ab_metric_scores(self._monitor.tasks, metric)
        other_scores = self._ab_metric_scores(other._monitor.tasks, metric)
        self_mean = sum(self_scores) / len(self_scores) if self_scores else 0.0
        other_mean = sum(other_scores) / len(other_scores) if other_scores else 0.0
        delta = round(self_mean - other_mean, 6)
        better = "self" if delta > 0 else ("other" if delta < 0 else "equal")

        t_stat: float | None = None
        p_val: float | None = None
        significant: bool | None = None
        effect_size: float | None = None
        try:
            from scipy import stats as _stats  # type: ignore
            if len(self_scores) >= 2 and len(other_scores) >= 2:
                # equal_var=False: Welch's t-test — 두 버전(프롬프트/모델)의 응답 분산이
                # 같다고 가정할 근거가 없으므로, 등분산을 전제하는 Student's t-test(기본값)보다
                # 안전한 기본 선택이다.
                _result = _stats.ttest_ind(self_scores, other_scores, equal_var=False)
                t_stat = float(_result.statistic)  # type: ignore[attr-defined]
                p_val = float(_result.pvalue)  # type: ignore[attr-defined]
                significant = p_val < 0.05

                # Cohen's d(Welch 호환형) — 표본 크기·분산이 다를 때 쓰는 비가중 평균분산 버전.
                import statistics as _stat_mod
                if len(self_scores) >= 2 and len(other_scores) >= 2:
                    _s1 = _stat_mod.variance(self_scores)
                    _s2 = _stat_mod.variance(other_scores)
                    _pooled_sd = ((_s1 + _s2) / 2.0) ** 0.5
                    if _pooled_sd > 1e-12:
                        effect_size = round((self_mean - other_mean) / _pooled_sd, 4)
        except ImportError:
            pass  # scipy 없으면 t-검정/효과크기 생략

        sample_size_warning: str | None = None
        _min_n = min(len(self_scores), len(other_scores))
        if _min_n < min_recommended_samples:
            sample_size_warning = (
                f"Small sample size (self={len(self_scores)}, other={len(other_scores)}, "
                f"recommended minimum {min_recommended_samples}) — significance results "
                f"may be unreliable."
            )

        guardrail_results, guardrails_passed = self._check_ab_guardrails(other, guardrails)

        return {
            "metric": metric,
            "self_mean": round(self_mean, 6),
            "other_mean": round(other_mean, 6),
            "delta": delta,
            "better": better,
            "t_statistic": t_stat,
            "p_value": p_val,
            "significant": significant,
            "effect_size_cohens_d": effect_size,
            "sample_sizes": {"self": len(self_scores), "other": len(other_scores)},
            "sample_size_warning": sample_size_warning,
            "guardrail_results": guardrail_results,
            "guardrails_passed": guardrails_passed,
        }

    def _check_ab_guardrails(
        self, other: QuickEval, guardrails: list[dict[str, Any]] | None,
    ) -> tuple[list[dict[str, Any]], bool | None]:
        """Guardrail Metric 판정 — ``ab_test()``의 주 지표가 유의하게 개선돼도, 여기
        선언한 지표가 허용 범위를 넘으면 ``guardrails_passed=False``가 된다."""
        if not guardrails:
            return [], None

        results: list[dict[str, Any]] = []
        all_passed = True
        for g in guardrails:
            if "metric" not in g or "max_regression" not in g:
                raise ValueError(
                    f"guardrails: each entry needs 'metric' and 'max_regression', got {g!r}"
                )
            g_metric = g["metric"]
            direction = g.get("direction")
            max_regression = g["max_regression"]
            if direction not in ("higher_is_better", "lower_is_better"):
                raise ValueError(
                    "guardrails: 'direction' is required and must be 'higher_is_better' or "
                    f"'lower_is_better' (no implicit default — got {direction!r} for "
                    f"metric {g_metric!r}). An implicit default risks silently judging the "
                    "wrong direction."
                )

            self_vals = self._ab_metric_scores(self._monitor.tasks, g_metric)
            other_vals = self._ab_metric_scores(other._monitor.tasks, g_metric)
            self_g_mean = sum(self_vals) / len(self_vals) if self_vals else None
            other_g_mean = sum(other_vals) / len(other_vals) if other_vals else None

            passed = True
            if self_g_mean is not None and other_g_mean is not None:
                if direction == "higher_is_better":
                    passed = self_g_mean >= other_g_mean - max_regression
                else:
                    passed = self_g_mean <= other_g_mean + max_regression
            all_passed = all_passed and passed

            results.append({
                "metric": g_metric,
                "direction": direction,
                "max_regression": max_regression,
                "self_mean": round(self_g_mean, 6) if self_g_mean is not None else None,
                "other_mean": round(other_g_mean, 6) if other_g_mean is not None else None,
                "passed": passed,
            })

        return results, all_passed

    @staticmethod
    def ab_test_nway(
        variants: dict[str, QuickEval],
        *,
        metric: str = "accuracy_score",
        fdr_alpha: float = 0.05,
        min_recommended_samples: int = 30,
    ) -> dict[str, Any]:
        """3개 이상의 버전(variant)을 지표 하나로 동시에 비교한다 (E4 확장 — N-way A/B).

        ``ab_test()``는 두 버전만 비교한다 — 프롬프트 v1/v2/v3처럼 셋 이상을 동시에
        비교하려면 ``ab_test()``를 반복 호출해 pairwise p-value를 여러 개 만들게 되는데,
        비교 쌍이 늘어날수록 우연히 유의해 보이는 쌍이 늘어나는 다중비교 문제가 생긴다
        (5개 버전 = 10쌍, α=0.05 기준 최소 1쌍은 우연히 유의할 확률이 40%를 넘는다).
        이 메서드는 모든 쌍을 비교한 뒤 Benjamini-Hochberg FDR 보정(``_benjamini_hochberg``)을
        일괄 적용해 ``significant_fdr``로 노출한다 — ``significant``(원시 p-value 기준)와
        ``significant_fdr``(보정 후) 둘 다 남겨 차이를 볼 수 있게 한다.

        ``self``를 특정 버전으로 취급하지 않는다 — ``ab_test()``와 달리 이름 붙은
        ``QuickEval`` 인스턴스 집합을 받는 정적 메서드다(3개 이상 버전 사이엔
        "기준(self) vs 나머지"라는 비대칭이 자연스럽지 않기 때문).

        Args:
            variants: ``{버전 이름: QuickEval 인스턴스}`` — 최소 2개, 순서 무관.
            metric: 비교할 지표명 — ``ab_test()``와 동일한 규칙(``TaskResult`` 속성 또는
                ``task.extra`` 키).
            fdr_alpha: FDR 보정 후 유의성 판정 기준(기본 0.05, ``ab_test()``의 고정
                유의수준 0.05와 동일 기본값).
            min_recommended_samples: 이 미만인 버전에는 ``sample_size_warnings``에 경고를
                담는다(검정 자체는 그대로 진행).

        Returns:
            ``{"metric", "variant_stats": {name: {"mean", "n"}}, "pairwise": [{"a", "b",
            "delta", "better", "t_statistic", "p_value", "p_value_fdr_adjusted",
            "significant", "significant_fdr", "effect_size_cohens_d"}], "fdr_alpha",
            "fdr_method", "sample_size_warnings"}``.

        Note:
            mSPRT(always-valid sequential inference)는 이 메서드에 포함하지 않았다 —
            중간 확인(peeking)마다 반복적으로 유효한 p-value를 내려면 검정 통계량
            선택·경계값 계산의 통계적 정합성을 별도로 전문 검토해야 하는데, 이번 세션에서
            그 확신을 얻지 못했다. 잘못된 통계 도구를 SDK에 넣는 것보다 없는 편이 낫다는
            원칙에 따라 의도적으로 보류한다.
        """
        if len(variants) < 2:
            raise ValueError(
                f"ab_test_nway: at least 2 variants required, got {len(variants)}"
            )

        variant_stats: dict[str, dict[str, Any]] = {}
        scores_by_name: dict[str, list[float]] = {}
        sample_size_warnings: list[str] = []
        for name, qe in variants.items():
            scores = qe._ab_metric_scores(qe._monitor.tasks, metric)
            scores_by_name[name] = scores
            mean = sum(scores) / len(scores) if scores else 0.0
            variant_stats[name] = {"mean": round(mean, 6), "n": len(scores)}
            if len(scores) < min_recommended_samples:
                sample_size_warnings.append(
                    f"'{name}' has a small sample size (n={len(scores)}, recommended "
                    f"minimum {min_recommended_samples}) — significance results may be "
                    f"unreliable."
                )

        names = list(variants.keys())
        pairwise: list[dict[str, Any]] = []
        raw_p_values: list[float | None] = []
        # _stats(모듈 아니면 None)로 가용성을 표현한다 — 별도 bool 플래그(_scipy_available)
        # 대신 이렇게 하면 아래 `if _stats is not None` 분기 안에서 타입 체커가 _stats를
        # "바인딩됨"으로 좁힐 수 있다(플래그와 변수가 분리돼 있으면 체커가 둘의 관계를
        # 추론하지 못해 possibly-unbound로 오탐한다).
        _stats: Any = None
        try:
            from scipy import stats as _stats  # type: ignore
        except ImportError:
            pass

        import itertools
        import statistics as _stat_mod
        for a_name, b_name in itertools.combinations(names, 2):
            a_scores, b_scores = scores_by_name[a_name], scores_by_name[b_name]
            a_mean, b_mean = variant_stats[a_name]["mean"], variant_stats[b_name]["mean"]
            delta = round(a_mean - b_mean, 6)
            better = a_name if delta > 0 else (b_name if delta < 0 else "equal")

            t_stat: float | None = None
            p_val: float | None = None
            effect_size: float | None = None
            if _stats is not None and len(a_scores) >= 2 and len(b_scores) >= 2:
                _result = _stats.ttest_ind(a_scores, b_scores, equal_var=False)
                t_stat = float(_result.statistic)  # type: ignore[attr-defined]
                p_val = float(_result.pvalue)  # type: ignore[attr-defined]
                _s1, _s2 = _stat_mod.variance(a_scores), _stat_mod.variance(b_scores)
                _pooled_sd = ((_s1 + _s2) / 2.0) ** 0.5
                if _pooled_sd > 1e-12:
                    effect_size = round((a_mean - b_mean) / _pooled_sd, 4)

            raw_p_values.append(p_val)
            pairwise.append({
                "a": a_name, "b": b_name, "delta": delta, "better": better,
                "t_statistic": t_stat, "p_value": p_val,
                "significant": (p_val < 0.05) if p_val is not None else None,
                "effect_size_cohens_d": effect_size,
            })

        adjusted_p_values = _benjamini_hochberg(raw_p_values)
        for entry, p_adj in zip(pairwise, adjusted_p_values):
            entry["p_value_fdr_adjusted"] = p_adj
            entry["significant_fdr"] = (p_adj < fdr_alpha) if p_adj is not None else None

        return {
            "metric": metric,
            "variant_stats": variant_stats,
            "pairwise": pairwise,
            "fdr_alpha": fdr_alpha,
            "fdr_method": "benjamini_hochberg",
            "sample_size_warnings": sample_size_warnings,
        }

    def ab_test_sequential(
        self,
        other: QuickEval,
        *,
        metric: str = "accuracy_score",
        tau: float,
        alpha: float = 0.05,
    ) -> dict[str, Any]:
        """mSPRT(mixture Sequential Probability Ratio Test) 기반 always-valid A/B 비교.

        ``ab_test()``(Welch's t-test)는 **고정 표본 크기**를 가정한다 — 데이터가 쌓이는
        도중 결과를 여러 번 확인(peeking)하고 그때그때 유의성을 판단하면, 실제
        위양성률이 명목 ``alpha``보다 커진다(최적 정지 편향 — "유리해 보일 때 멈추기").
        AI 에이전트 평가는 태스크가 실시간으로 쌓이는 경우가 많아 "지금까지의 결과가
        유의한가"를 반복해서 확인하고 싶은 상황이 자연스러운데, ``ab_test()``를 그
        용도로 반복 호출하면 이 편향에 그대로 노출된다. 이 메서드는 Johari et al.(2015)
        *"Always Valid Inference"* 의 가우시안 혼합 SPRT를 구현해, **몇 번을 호출하든
        (언제 멈추든) 위양성률이 ``alpha``를 넘지 않는다는 보장**을 준다 — 정확한 통계적
        근거는 ``_msprt_log_likelihood_ratio()``/``_always_valid_p_value()`` docstring
        참고.

        Args:
            other: 비교할 다른 QuickEval 인스턴스.
            metric: 비교할 지표명 — ``ab_test()``와 동일 규칙.
            tau: 혼합 사전분포의 표준편차 — "감지하고 싶은 효과 크기의 스케일"을
                나타낸다. **암묵적 기본값을 두지 않는다**(``ab_test``의
                Guardrail Metric ``direction``과 같은 이유 — 잘못 짐작한 기본값이
                조용히 검정력을 떨어뜨리는 위험을 피한다). 위양성률 통제(통계적
                유효성)는 ``tau`` 값과 무관하게 항상 성립하지만, ``tau``가 실제 효과
                크기와 동떨어지면 검정력만 낮아진다(판정이 늦어질 뿐, 틀리지 않는다).
                시작점으로는 지표의 표준편차의 0.1~1배 정도(가장 작게 감지하고 싶은
                차이의 스케일)를 고려할 것.
            alpha: 유의수준(기본 0.05) — ``always_valid_p_value <= alpha``이면 유의.

        Returns:
            ``{"metric", "self_mean", "other_mean", "delta", "variance", "tau",
            "always_valid_p_value", "significant", "alpha", "sample_sizes", "warning"}``.
            ``warning``은 표본 부족(각 그룹 2개 미만)으로 분산을 추정할 수 없을 때만
            채워지며, 그 경우 ``always_valid_p_value``/``significant``는 ``None``이다.
        """
        self_scores = self._ab_metric_scores(self._monitor.tasks, metric)
        other_scores = self._ab_metric_scores(other._monitor.tasks, metric)
        self_mean = sum(self_scores) / len(self_scores) if self_scores else 0.0
        other_mean = sum(other_scores) / len(other_scores) if other_scores else 0.0
        theta_hat = round(self_mean - other_mean, 6)

        variance: float | None = None
        warning: str | None = None
        if len(self_scores) >= 2 and len(other_scores) >= 2:
            import statistics as _stat_mod
            variance = (
                _stat_mod.variance(self_scores) / len(self_scores)
                + _stat_mod.variance(other_scores) / len(other_scores)
            )
        else:
            warning = (
                f"Not enough samples to estimate variance (self={len(self_scores)}, "
                f"other={len(other_scores)}, each group needs at least 2) — skipping "
                "the always-valid verdict."
            )

        p_value: float | None = None
        significant: bool | None = None
        if variance is not None and variance > 0:
            p_value = _always_valid_p_value(theta_hat, variance, tau)
            if p_value is not None:
                p_value = round(p_value, 6)
                significant = p_value <= alpha
        elif variance == 0.0:
            warning = "Both groups have zero variance (all values identical) — skipping the verdict."

        return {
            "metric": metric,
            "self_mean": round(self_mean, 6),
            "other_mean": round(other_mean, 6),
            "delta": theta_hat,
            "variance": variance,
            "tau": tau,
            "always_valid_p_value": p_value,
            "significant": significant,
            "alpha": alpha,
            "sample_sizes": {"self": len(self_scores), "other": len(other_scores)},
            "warning": warning,
        }

    def cached(
        self,
        ttl: float = 3600,
        cache_key_fn: Callable | None = None,
    ) -> Callable:
        """응답 캐싱 데코레이터를 반환한다 (E5).

        캐시 히트 시 함수를 호출하지 않고 저장된 응답을 반환한다.
        에이전트 비용을 줄이기 위한 선택적 최적화.

        Args:
            ttl: 캐시 유효 시간(초, 기본 3600).
            cache_key_fn: 커스텀 캐시 키 생성 함수 ``(*args, **kwargs) -> str``.
                ``None`` 이면 ``str(args)+str(kwargs)`` 해시 사용.

        Returns:
            데코레이터 함수.

        Example::

            @eval.cached(ttl=600)
            @eval.qa
            def agent(question: str, ground_truth: str = "") -> str:
                return llm.predict(question)
        """
        import time as _t_mod
        if not hasattr(self, "_response_cache"):
            self._response_cache: dict[str, Any] = {}

        def _make_key(*args, **kwargs) -> str:
            if cache_key_fn is not None:
                try:
                    return str(cache_key_fn(*args, **kwargs))
                except Exception:
                    pass
            return str(hash(str(args) + str(sorted(kwargs.items()))))

        def decorator(func: Callable) -> Callable:
            import inspect as _inspect

            if _inspect.iscoroutinefunction(func):
                # H3: async 함수 지원
                @functools.wraps(func)
                async def async_wrapper(*args, **kwargs):
                    _key = _make_key(*args, **kwargs)
                    _now = _t_mod.time()
                    _cached = self._response_cache.get(_key)
                    if _cached is not None:
                        _val, _expiry = _cached
                        if _now < _expiry:
                            return _val
                    _result = await func(*args, **kwargs)
                    self._response_cache[_key] = (_result, _now + ttl)
                    return _result
                return async_wrapper  # type: ignore[return-value]
            else:
                @functools.wraps(func)
                def wrapper(*args, **kwargs):
                    _key = _make_key(*args, **kwargs)
                    _now = _t_mod.time()
                    _cached = self._response_cache.get(_key)
                    if _cached is not None:
                        _val, _expiry = _cached
                        if _now < _expiry:
                            return _val
                    _result = func(*args, **kwargs)
                    self._response_cache[_key] = (_result, _now + ttl)
                    return _result
                return wrapper
        return decorator

    def watch(
        self,
        directory: str | None = None,
        callback: Callable | None = None,
        max_watched_files: int = 10_000,
    ) -> Any:
        """디렉토리의 새 JSON 결과 파일을 감시해 자동으로 replay한다 (E6).

        ``watchdog`` 라이브러리가 있으면 이벤트 기반으로, 없으면 5초 폴링으로 작동한다.

        Args:
            directory: 감시할 디렉토리 (기본: output_dir).
            callback: 새 파일 감지 시 호출되는 콜백 ``(file_path: str) -> None``.
            max_watched_files: ``_seen`` 집합 최대 크기 (기본 10,000).
                초과 시 오래된 항목을 제거해 메모리 누수를 방지한다 (H4).

        Returns:
            ``.stop()`` 메서드를 가진 감시 핸들 객체.
        """
        import os as _os
        import threading as _th

        _dir = directory or self._monitor.output_dir or "results"
        _seen = set(_os.listdir(_dir)) if _os.path.isdir(_dir) else set()

        class _WatchHandle:
            # self_h (self가 아닌): 중첩 클래스 안에서 바깥 watch()의 self를
            # 그대로 참조(self.replay(...))해야 하므로 이름 충돌을 피한다.
            def __init__(self_h) -> None:  # pyright: ignore[reportSelfClsParameterName]
                self_h._stopped = False
                self_h._thread = _th.Thread(target=self_h._run, daemon=True)
                self_h._thread.start()

            def _run(self_h) -> None:  # pyright: ignore[reportSelfClsParameterName]
                import time as _t
                nonlocal _seen
                while not self_h._stopped:
                    try:
                        _current = set(_os.listdir(_dir)) if _os.path.isdir(_dir) else set()
                        _new = _current - _seen
                        for _fname in _new:
                            if _fname.endswith(".json"):
                                _fpath = _os.path.join(_dir, _fname)
                                try:
                                    self.replay(_fpath)
                                    if callback:
                                        callback(_fpath)
                                except Exception as _e:
                                    logger.debug("watch: file processing failed (ignored): %s", _e)
                        _seen.update(_current)
                        # H4: _seen 집합 크기 상한 — 메모리 누수 방지
                        if len(_seen) > max_watched_files:
                            _trim = len(_seen) - max_watched_files
                            _seen -= set(list(_seen)[:_trim])
                    except Exception as _e:
                        logger.debug("watch: polling failed (ignored): %s", _e)
                    _t.sleep(5)

            def stop(self_h) -> None:  # pyright: ignore[reportSelfClsParameterName]
                self_h._stopped = True

        return _WatchHandle()

    # ------------------------------------------------------------------
    # Harness 게이팅 / 요약
    # ------------------------------------------------------------------

    def harness_gate(
        self,
        min_group_score: float = 0.7,
        required_groups: list[str] | None = None,
        fail_on_warn: bool = False,
    ) -> dict[str, Any]:
        """Harness 그룹 점수 기반 CI/CD 게이팅.

        Args:
            min_group_score: 각 그룹의 최소 허용 점수 (기본 0.7).
            required_groups: 검사할 그룹 목록 (기본: 점수가 있는 모든 그룹).
                예: ``["A", "D", "E"]`` — Goal·Performance·Security만 검사.
            fail_on_warn: ``True`` 이면 ``warn`` 상태도 실패로 처리.

        Returns:
            ``{"passed": bool, "groups": {...}, "failed_groups": [...]}``

        Raises:
            SystemExit(1): 게이팅 실패 시.

        Example::

            eval = QuickEval(
                "results/",
                instructions=InstructionConfig(required_keywords=["result"]),
                sla=SLAConfig(p95_ms=3000),
            )

            @eval.qa
            def my_agent(question, ground_truth=""): ...

            my_agent("test", ground_truth="answer")
            eval.harness_gate(min_group_score=0.7, required_groups=["A", "D"])
        """
        import sys

        report = self._monitor.generate_report()
        harness_groups = (report.extra_metrics or {}).get("harness_groups", {})

        if not harness_groups:
            logger.warning("[harness_gate] No harness data available — skipping gate")
            return {"passed": True, "groups": {}, "failed_groups": []}

        results: dict[str, Any] = {}
        failed: list[str] = []

        groups_to_check = required_groups or [
            k for k in harness_groups
            if k != "overall" and isinstance(harness_groups[k], dict)
        ]

        for group_name in groups_to_check:
            group_data = harness_groups.get(group_name, {})
            if not isinstance(group_data, dict):
                continue
            score = group_data.get("score")
            status = group_data.get("status", "n/a")
            if score is None:
                results[group_name] = {"score": None, "status": "n/a", "passed": True}
                continue
            passed = float(score) >= min_group_score
            if fail_on_warn and status == "warn":
                passed = False
            results[group_name] = {
                "score": round(float(score), 3),
                "status": status,
                "passed": passed,
            }
            if not passed:
                failed.append(group_name)

        overall_passed = len(failed) == 0

        print(f"\n{'=' * 50}")
        print(f"Harness Gate: {'PASSED' if overall_passed else 'FAILED'}")
        for g, r in results.items():
            icon = "[PASS]" if r["passed"] else "[FAIL]"
            score_str = f"{r['score']:.3f}" if r["score"] is not None else "n/a"
            print(f"  {icon} Group {g}: {score_str} ({r['status']})")
        if failed:
            print(f"\nFailed groups: {failed}")
        print(f"{'=' * 50}\n")

        if not overall_passed:
            sys.exit(1)

        return {"passed": overall_passed, "groups": results, "failed_groups": failed}

    def harness_summary(self) -> dict[str, Any]:
        """Harness 그룹별 요약 리포트를 반환합니다.

        Returns:
            ``{"overall": float | None, "groups": {A: {score, status, details}, ...}}``

        Example::

            s = eval.harness_summary()
            print(f"Overall: {s['overall']}")
            for group, data in s['groups'].items():
                print(f"  Group {group}: {data['score']}")
        """
        report = self._monitor.generate_report()
        harness_groups = (report.extra_metrics or {}).get("harness_groups", {})

        if not harness_groups:
            return {"overall": None, "groups": {}}

        group_summary: dict[str, Any] = {}
        for k, v in harness_groups.items():
            if k == "overall":
                continue
            if isinstance(v, dict):
                group_summary[k] = {
                    "score": v.get("score"),
                    "status": v.get("status", "n/a"),
                    "details": v.get("details", {}),
                }

        overall = harness_groups.get("overall", {})
        overall_score = overall.get("score") if isinstance(overall, dict) else None

        return {"overall": overall_score, "groups": group_summary}

    def __repr__(self) -> str:
        total = self._monitor.task_count  # D7: task_count property 사용
        return f"QuickEval(output_dir={self._monitor.output_dir!r}, tasks={total})"


# ---------------------------------------------------------------------------
# SPEC-010: Harness Gate A-G 베이스라인 회귀 판정 — CLI(cli/gate.py)와 Python API
# (HarnessEvaluationGate) 양쪽이 동일한 판정 공식을 공유하도록 이 모듈에 둔다.
# ---------------------------------------------------------------------------

def _compute_gate_regressions(
    current_scores: Mapping[str, float | None],
    baseline_scores: Mapping[str, float | None],
    regression_threshold: float,
) -> list[dict[str, Any]]:
    """Harness Gate A-G 점수가 베이스라인 대비 회귀했는지 판정한다.

    ``cli/gate.py::_check_regression()``이 5개 평면 지표(TCR/accuracy 등)에 쓰는 것과
    동일한 판정 공식(direction="min" 방식 — 현재값이 ``baseline × (1 - threshold)``
    미만이면 회귀)을 Gate 점수에도 그대로 적용한다. 새 판정 방식을 발명하지 않고
    기존 공식을 재사용해 CLI와 Python API(``HarnessEvaluationGate``)가 "회귀"의 정의를
    공유하게 한다(SPEC-010 REQ-2/REQ-3).

    Args:
        current_scores: 현재 Gate 점수, ``{"A": 0.82, "B": None, ...}`` 형식.
        baseline_scores: 베이스라인 Gate 점수, 동일 형식. 값이 ``None``이거나 숫자가
            아니거나 0이면 해당 Gate는 비교 대상에서 제외한다(분모 0 guard).
        regression_threshold: 허용 회귀 비율 (0.05 = 5%).

    Returns:
        회귀가 감지된 Gate 목록. 각 항목:
        ``{"gate": str, "baseline_score": float, "current_score": float, "delta": float}``.
    """
    regressions: list[dict[str, Any]] = []
    for gate_id, current in current_scores.items():
        if current is None:
            continue
        baseline_val = baseline_scores.get(gate_id)
        if baseline_val is None or not isinstance(baseline_val, (int, float)):
            continue
        base = float(baseline_val)
        if base == 0.0:
            continue  # 분모 0 guard
        current_f = float(current)
        if current_f < base * (1.0 - regression_threshold):
            regressions.append({
                "gate": gate_id,
                "baseline_score": round(base, 4),
                "current_score": round(current_f, 4),
                "delta": round(current_f - base, 4),
            })
    return regressions


def _normalize_gate_score_dict(raw: dict[str, Any] | None) -> dict[str, float | None]:
    """``baseline`` 인자로 받은 dict를 ``{"A": float|None, ...}`` 평면 형식으로 정규화한다.

    두 가지 입력 형태를 모두 허용한다(SPEC-010 REQ-3의 사용 편의성):

    - 평면 형식: ``{"A": 0.82, "B": 0.74, ...}``
    - 리포트 형식: ``{"A": {"score": 0.82, ...}, "B": {...}, ...}``
      (``report.extra_metrics["harness_groups"]``를 그대로 베이스라인으로 저장한 경우)
    """
    if not raw:
        return {}
    normalized: dict[str, float | None] = {}
    for key, value in raw.items():
        if isinstance(value, dict):
            score = value.get("score")
        else:
            score = value
        if score is None:
            normalized[key] = None
        else:
            try:
                normalized[key] = float(score)
            except (TypeError, ValueError):
                normalized[key] = None
    return normalized


# ---------------------------------------------------------------------------
# HarnessEvaluationGate — Group A-G 종합 배포 판정 도구
# ---------------------------------------------------------------------------

class HarnessEvaluationGate:
    """Group A-G Harness Config 기반 종합 배포 판정 도구.

    ``PerformanceMonitor.generate_report()``가 반환한 ``EvaluationReport``에서
    harness_groups 데이터를 읽어 Group A-G 전체를 한 번에 평가한다.
    ``agent-eval gate`` CLI의 Python API 버전이며, CI/CD 파이프라인에서
    자동 배포 차단에 사용한다.

    Args:
        report: ``PerformanceMonitor.generate_report()`` 반환값.
        min_group_score: 각 그룹 최소 허용 점수 (기본 0.7 = 70%). ``group_thresholds``에
            없는 그룹의 기본 임계값으로도 쓰인다.
        required_groups: 검사할 그룹 목록. ``None``이면 점수가 있는 모든 그룹.
            예: ``["A", "D", "E"]`` — Goal·Performance·Security만 검사.
        fail_on_warn: ``True``이면 ``warn`` 상태도 실패로 처리.
        group_thresholds: Gate별 개별 최소 점수. 예: ``{"E": 0.95, "A": 0.6}`` —
            보안처럼 리스크가 큰 Gate는 더 엄격하게, 나머지는 ``min_group_score``를 그대로
            쓸 수 있다. ``QuickEval.gate(gate_thresholds=...)`` / CLI ``agent-eval gate
            --gate-thresholds``와 동일한 개념이며 이 클래스에만 없던 기능을 대칭적으로 추가한 것이다.
        strict_required: ``True``이면 ``required_groups``에 명시적으로 지정한 그룹의 점수가
            ``None``(해당 Gate의 Harness Config를 아예 설정하지 않아 측정 자체가 안 된 경우)일 때
            실패로 처리한다. 기본값 ``False``는 기존 동작과 100% 동일(측정 안 된 그룹은 통과) —
            "꺼진 Gate가 조용히 통과되는" 것을 막고 싶을 때만 옵트인한다. ``required_groups``를
            생략(자동 탐지)한 그룹에는 적용되지 않는다 — 명시적으로 요구한 Gate에만 강제한다.

    Example::

        from agent_evaluator import PerformanceMonitor, HarnessEvaluationGate
        from agent_evaluator import InstructionConfig, SLAConfig
        from agent_evaluator.decorators import agent_eval

        monitor = PerformanceMonitor(output_dir="results/")

        @agent_eval(monitor, task_type="qa",
            instructions=InstructionConfig(required_keywords=["서울"], fail_on_violation=True),
            sla=SLAConfig(p95_ms=3000, fail_on_violation=True),
        )
        def my_agent(question, ground_truth=""): ...

        my_agent("한국의 수도는?", ground_truth="서울")

        report = monitor.generate_report()
        gate = HarnessEvaluationGate(report)
        result = gate.evaluate()
        # → {"passed": True, "groups": {"A": {...}, "D": {...}}, "violations": [], "summary": {...}}

        # CI/CD — 실패 시 sys.exit(1)
        gate.enforce()

        # 특정 그룹만 검사
        HarnessEvaluationGate(report, required_groups=["A", "E"]).enforce()

        # Gate별 개별 임계값 + 미측정 시 강제 실패
        HarnessEvaluationGate(
            report,
            required_groups=["A", "E"],
            group_thresholds={"E": 0.95},
            strict_required=True,
        ).enforce()
    """

    def __init__(
        self,
        report: Any,
        *,
        min_group_score: float = 0.7,
        required_groups: list[str] | None = None,
        fail_on_warn: bool = False,
        group_thresholds: dict[str, float] | None = None,
        strict_required: bool = False,
    ) -> None:
        self._report = report
        self._min_group_score = min_group_score
        self._required_groups = required_groups
        self._fail_on_warn = fail_on_warn
        self._group_thresholds = group_thresholds or {}
        self._strict_required = strict_required
        self._result: dict[str, Any] | None = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def evaluate(
        self,
        baseline: dict[str, Any] | None = None,
        regression_threshold: float = 0.05,
    ) -> dict[str, Any]:
        """Group A-G 전체를 평가하고 결과 dict를 반환한다.

        Args:
            baseline: (SPEC-010, 선택) 이전 배포의 Gate 점수. 다음 두 형식을 모두 지원한다 —
                평면 형식 ``{"A": 0.82, "B": 0.74, ...}`` 또는 이전 ``report.extra_metrics
                ["harness_groups"]``를 그대로 저장한 리포트 형식 ``{"A": {"score": 0.82, ...}}``.
                생략(``None``, 기본값) 시 정적 임계값 판정만 수행 — 기존 동작과 100% 동일.
            regression_threshold: (SPEC-010) 허용 회귀 비율(0.05 = 5%). ``baseline``이
                주어졌을 때만 사용된다. 각 Gate 점수가 베이스라인 대비 이 비율을 초과해
                하락하면 회귀로 판정한다(``cli/gate.py --fail-on-regression``과 동일한
                판정 공식 — ``_compute_gate_regressions()`` 공유).

        Returns:
            ``{
                "passed": bool,
                "groups": {
                    "A": {"score": float|None, "status": str, "passed": bool},
                    ...
                },
                "violations": [{"group": str, "score": float, "status": str}],
                "summary": {
                    "total_groups": int,
                    "passed_groups": int,
                    "overall_score": float|None,
                },
                "regressions": [  # baseline이 주어졌을 때만 포함되는 키
                    {"gate": "A", "baseline_score": 0.82, "current_score": 0.74, "delta": -0.08},
                ],
            }``

        Example::

            result = gate.evaluate()
            if not result["passed"]:
                for v in result["violations"]:
                    print(f"Group {v['group']} failed: {v['score']:.3f}")

            # SPEC-010: 베이스라인 회귀 비교
            result = gate.evaluate(baseline=previous_harness_groups, regression_threshold=0.05)
            for reg in result.get("regressions", []):
                print(f"Gate {reg['gate']} regressed: {reg['baseline_score']} → {reg['current_score']}")
        """
        harness_groups = (getattr(self._report, "extra_metrics", None) or {}).get(
            "harness_groups", {}
        )

        if not harness_groups:
            self._result = {
                "passed": True,
                "groups": {},
                "violations": [],
                "summary": {"total_groups": 0, "passed_groups": 0, "overall_score": None},
            }
            if baseline is not None:
                self._result["regressions"] = []
            return self._result

        # 구조변경③(3경로 완전 통합): gates/base.py의 evaluate_gate_scores()가
        # score/threshold/status → passed 루프의 단일 정본 — QuickEval.gate()·
        # cli/gate.py와 동일 함수를 호출한다(이전엔 세 곳이 이 루프를 각자 재구현했다).
        _gate_ids = list(self._required_groups) if self._required_groups is not None else None
        results: dict[str, Any] = evaluate_gate_scores(
            harness_groups,
            gate_ids=_gate_ids,
            thresholds=self._group_thresholds,
            default_threshold=self._min_group_score,
            strict_required=self._strict_required,
            fail_on_warn=self._fail_on_warn,
        )

        # insufficient_data_warnings는 evaluate_gate_scores()가 details를 보지 않으므로
        # (score/status만 다룬다) 여기서 별도로 덧붙인다 — 기존 출력 shape 그대로.
        for group_name, group_result in results.items():
            group_data = harness_groups.get(group_name, {})
            details = group_data.get("details") if isinstance(group_data, dict) else None
            warnings = (
                details.get("insufficient_data_warnings") if isinstance(details, dict) else None
            )
            if warnings:
                group_result["insufficient_data_warnings"] = warnings
            # HarnessEvaluationGate 기존 계약: score는 소수점 3자리(다른 두 경로는 4자리) —
            # 재반올림.
            if group_result.get("score") is not None:
                group_result["score"] = round(group_result["score"], 3)

        violations: list[dict[str, Any]] = []
        for group_name, group_result in results.items():
            if group_result.get("passed"):
                continue
            if group_result.get("not_measured"):
                violations.append({
                    "group": group_name, "score": None, "status": "n/a",
                    "reason": "not_measured",
                })
            else:
                violations.append({
                    "group": group_name,
                    "score": group_result.get("score"),
                    "status": group_result.get("status"),
                })

        overall = harness_groups.get("overall", {})
        overall_score = overall.get("score") if isinstance(overall, dict) else None
        passed_count = sum(1 for r in results.values() if r.get("passed", True))

        _passed = len(violations) == 0

        self._result = {
            "passed": _passed,
            "groups": results,
            "violations": violations,
            "summary": {
                "total_groups": len(results),
                "passed_groups": passed_count,
                "overall_score": round(float(overall_score), 3) if overall_score is not None else None,
            },
        }

        # SPEC-010 REQ-3: baseline이 주어졌을 때만 회귀 비교를 수행한다 — 미지정 시(기본값)
        # 기존 dict 형태(regressions 키 없음)와 100% 동일해야 하므로 이 블록 전체가 조건부다.
        if baseline is not None:
            _current_scores: dict[str, float | None] = {
                name: r.get("score") for name, r in results.items()
            }
            _baseline_scores = _normalize_gate_score_dict(baseline)
            _regressions = _compute_gate_regressions(
                _current_scores, _baseline_scores, regression_threshold
            )
            self._result["regressions"] = _regressions
            if _regressions:
                self._result["passed"] = False

        return self._result

    def enforce(
        self,
        exit_on_fail: bool = True,
        *,
        baseline: dict[str, Any] | None = None,
        regression_threshold: float = 0.05,
    ) -> HarnessEvaluationGate:
        """``evaluate()``를 실행하고 실패 시 ``sys.exit(1)``을 호출한다.

        Args:
            exit_on_fail: ``False``로 설정하면 ``sys.exit`` 없이 결과만 반환.
            baseline: (SPEC-010, 선택) ``evaluate()``에 그대로 전달되는 베이스라인 —
                CI 엔트리포인트인 ``enforce()``에서도 베이스라인 회귀 시 종료되도록 지원한다.
            regression_threshold: (SPEC-010) ``baseline`` 사용 시 허용 회귀 비율.

        Returns:
            ``self`` — 메서드 체이닝용.

        Raises:
            SystemExit(1): 게이팅 실패 시 (``exit_on_fail=True`` 기본값일 때. 베이스라인 회귀도
                포함 — ``baseline`` 지정 시 회귀가 있으면 ``passed=False``가 되어 함께 종료된다.)

        Example::

            HarnessEvaluationGate(report).enforce()          # CI/CD — 실패 시 종료
            result = gate.enforce(exit_on_fail=False).result  # dry-run
            HarnessEvaluationGate(report).enforce(baseline=previous_harness_groups)  # SPEC-010
        """
        import sys

        result = self.evaluate(baseline=baseline, regression_threshold=regression_threshold)
        self._print_result(result)
        if not result["passed"] and exit_on_fail:
            sys.exit(1)
        return self

    @classmethod
    def from_file(
        cls,
        result_file: str,
        *,
        min_group_score: float = 0.7,
        required_groups: list[str] | None = None,
        fail_on_warn: bool = False,
    ) -> HarnessEvaluationGate:
        """JSON 결과 파일에서 Gate를 직접 생성한다.

        Args:
            result_file: ``monitor.save_to_file()``이 생성한 JSON 경로.

        Returns:
            ``HarnessEvaluationGate`` 인스턴스.

        Example::

            gate = HarnessEvaluationGate.from_file("results/eval.json")
            gate.enforce()
        """
        import json

        with open(result_file, encoding="utf-8") as _f:
            data: dict[str, Any] = json.load(_f)

        class _ReportProxy:
            """JSON 데이터를 EvaluationReport처럼 노출하는 최소 프록시."""
            def __init__(self, extra: dict[str, Any]) -> None:
                self.extra_metrics = extra

        # JSON 최상위에 extra_metrics 또는 harness_groups 키가 있을 수 있음
        extra = data.get("extra_metrics") or {}
        if "harness_groups" not in extra and "harness_groups" in data:
            extra = {"harness_groups": data["harness_groups"]}

        return cls(
            _ReportProxy(extra),
            min_group_score=min_group_score,
            required_groups=required_groups,
            fail_on_warn=fail_on_warn,
        )

    # ------------------------------------------------------------------
    # Property
    # ------------------------------------------------------------------

    @property
    def result(self) -> dict[str, Any] | None:
        """마지막 ``evaluate()`` 또는 ``enforce()`` 결과. 호출 전에는 ``None``."""
        return self._result

    @property
    def passed(self) -> bool | None:
        """``evaluate()`` 호출 후 통과 여부. 호출 전에는 ``None``."""
        return self._result["passed"] if self._result is not None else None

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _print_result(self, result: dict[str, Any]) -> None:
        ok = result["passed"]
        summary = result["summary"]
        print(f"\n{'=' * 52}")
        print(f"  Harness Evaluation Gate: {'PASSED ✅' if ok else 'FAILED ❌'}")
        print(f"{'─' * 52}")
        for g in sorted(result["groups"]):
            r = result["groups"][g]
            icon = "✅" if r["passed"] else "❌"
            score_str = f"{r['score']:.3f}" if r["score"] is not None else "n/a"
            print(f"  {icon} Group {g}: {score_str}  ({r['status']})")
        print(f"{'─' * 52}")
        print(
            f"  Passed: {summary['passed_groups']}/{summary['total_groups']} groups"
            + (f"  |  Overall: {summary['overall_score']:.3f}" if summary["overall_score"] is not None else "")
        )
        if result["violations"]:
            print("\n  ⚠ Violations:")
            for v in result["violations"]:
                print(f"    Group {v['group']}: score={v['score']:.3f}  status={v['status']}")
        print(f"{'=' * 52}\n")

    def __repr__(self) -> str:
        status = "evaluated" if self._result else "pending"
        return (
            f"HarnessEvaluationGate("
            f"min_score={self._min_group_score}, "
            f"groups={self._required_groups!r}, "
            f"status={status!r})"
        )
