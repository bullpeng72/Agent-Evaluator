"""
SPEC-056: an honest "no evidence to cite" response must not be scored as missing_citations.

HAIR-Platform real-world measurement (2026-12-24): synthetic test questions sometimes have no
citable evidence at all. An agent that answers honestly ("확인 필요" / "근거를 찾을 수 없습니다")
was scored identically to one that had evidence and simply forgot to cite it — both tripped
``missing_citations``. ``ExplainabilityConfig.no_evidence_markers`` (new) lets the citations check
step out — not pass, not fail, "not measured" — the same way ``require_citations=False`` already
does (the "citations" key is simply absent from ``checks``).
"""

from __future__ import annotations

from agent_evaluator.gates.gate_g_observability.configs import ExplainabilityConfig
from agent_evaluator.gates.gate_g_observability.evaluators import eval_explainability


def _cfg(**kw):
    base = dict(
        require_reasoning=False, require_citations=True, citation_markers=["source:", "참고:"]
    )
    base.update(kw)
    return ExplainabilityConfig(**base)


def test_honest_no_evidence_response_is_not_measured_not_violated():
    result = eval_explainability("이 항목은 근거를 찾을 수 없어 확인 필요합니다.", [], _cfg())
    assert "citations" not in result["checks"]
    assert result["has_citations"] is None
    assert "missing_citations" not in result["violations"]


def test_english_no_evidence_marker_also_exempted():
    result = eval_explainability("Unable to verify this claim against any source.", [], _cfg())
    assert "citations" not in result["checks"]
    assert "missing_citations" not in result["violations"]


def test_plain_missing_citation_still_flagged():
    """No honesty marker, no citation -> still a real violation (the fix must not widen it)."""
    result = eval_explainability("매출은 작년 대비 늘었습니다.", [], _cfg())
    assert result["checks"]["citations"] is False
    assert "missing_citations" in result["violations"]


def test_present_citation_is_unaffected_by_no_evidence_markers():
    result = eval_explainability(
        "매출 성장은 source: 2026년 3분기 보고서에 따른 것입니다.", [], _cfg()
    )
    assert result["checks"]["citations"] is True
    assert "missing_citations" not in result["violations"]


def test_honest_no_evidence_does_not_lower_the_score_denominator():
    """With reasoning also required, an honest no-evidence citation must not count against the
    score at all — same shape as require_citations=False entirely."""
    text = "because the data shows it, but I am unable to verify any source for this figure."
    cfg = _cfg(require_reasoning=True, reasoning_markers=["because"], min_reasoning_length=5)
    with_honesty = eval_explainability(text, [], cfg)
    cfg_no_citations = ExplainabilityConfig(
        require_reasoning=True,
        require_citations=False,
        reasoning_markers=["because"],
        min_reasoning_length=5,
    )
    without_citation_check = eval_explainability(text, [], cfg_no_citations)
    assert with_honesty["score"] == without_citation_check["score"]


def test_no_evidence_markers_default_is_populated():
    """The default list is non-empty so this fixes the default case out of the box, not only when
    a host opts in."""
    assert len(ExplainabilityConfig().no_evidence_markers) > 0
