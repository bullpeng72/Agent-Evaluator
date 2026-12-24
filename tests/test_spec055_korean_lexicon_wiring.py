"""
SPEC-055: wires korean_lexicon.lexicon_advisory() (SPEC-047) into the output-check pipeline.

Before this, lexicon_advisory() was a fully-built, fully-tested public function
(tests/test_spec047_korean_lexicon.py) that nothing in the pipeline ever called — the module
export existed, but check_output()/_stored_checks()/_signal_findings() never imported it. A
consistent typo repeated throughout a document ("재택근무" -> "재근근무" everywhere) is invisible to
grounding.term_consistency() (it only catches a word that differs from evidence or from another
spot in the same document — a uniform typo has no such contrast), so this was the only mechanism
in the SDK that could catch it at all.

These tests verify the wiring end to end, and — just as importantly — that it never affects a
Gate score (korean_lexicon.py's own docstring: "Never feeds a Gate score").
"""

from __future__ import annotations

import pytest

from agent_evaluator import PerformanceMonitor, agent_eval
from agent_evaluator import korean_lexicon as kl
from agent_evaluator.findings import output_findings
from agent_evaluator.task_transforms import check_output

pytestmark = pytest.mark.skipif(not kl.available(), reason="kiwipiepy not installed")


def _pad(core: str, filler: str = "안정적인 흐름을 보이고 있는 보고서 내용을 검토하였다. ") -> str:
    text = core
    while sum(len(r) for r in kl._HANGUL_RUN.findall(text)) < 100:
        text += filler
    return text


# Same invented word used (and independently verified against this installed kiwipiepy model) by
# tests/test_spec047_korean_lexicon.py — reused here rather than the real-world "재근근무" example
# precisely because that file documents that OOV detection is model-version-dependent; this word
# is the one already pinned as reliable in this environment.
_TYPO_PASSAGE = _pad(
    "이번 분기 실적 보고서를 검토한 결과, 영업이익과 영업현금흐름 모두 전분기 대비 개선되었다. "
    "계약서의 이모니즘 조항도 함께 확인했으며, 향후 재무제표 작성 시 참고하기로 했다."
)
_CLEAN_PASSAGE = _pad(
    "이번 분기 실적 보고서를 검토한 결과, 영업이익과 영업현금흐름 모두 전분기 대비 개선되었다. "
    "향후 재무제표 작성 시 이번 결과를 참고하기로 했다."
)


class _FakeResponse:
    """Minimal object with a .response attribute, what check_output() reads via getattr."""

    def __init__(self, text: str):
        self.response = text
        self.context = None
        self.extra = {}


def test_check_output_sets_korean_lexicon_key():
    task = _FakeResponse(_TYPO_PASSAGE)
    out = check_output(task, {}, request="분기 실적 검토")
    signals = out.extra["output_signals"]
    assert signals["korean_lexicon"] is not None
    assert signals["korean_lexicon"]["advisory"] is True
    assert any(w["word"] == "이모니즘" for w in signals["korean_lexicon"]["words"])


def test_stored_checks_surfaces_korean_lexicon_advisory():
    task = _FakeResponse(_TYPO_PASSAGE)
    out = check_output(task, {}, request="분기 실적 검토")
    checks = out.extra["output_signals"]["checks"]
    assert "korean_lexicon_advisory" in checks
    assert checks["korean_lexicon_advisory"]["advisory"] is True
    assert checks["korean_lexicon_advisory"]["status"] == "warn"


def test_stored_checks_includes_clean_pass_too():
    """Shown whenever measured (pass or warn) — same rule as term_consistency, not only on a hit."""
    task = _FakeResponse(_CLEAN_PASSAGE)
    out = check_output(task, {}, request="분기 실적 검토")
    checks = out.extra["output_signals"]["checks"]
    assert "korean_lexicon_advisory" in checks
    assert checks["korean_lexicon_advisory"]["status"] == "pass"


def test_short_text_is_not_measured_and_absent_from_checks():
    task = _FakeResponse("짧은 응답입니다.")
    out = check_output(task, {}, request="질문")
    assert out.extra["output_signals"]["korean_lexicon"] is None
    assert "korean_lexicon_advisory" not in out.extra["output_signals"]["checks"]


def test_output_findings_surfaces_a_warn_finding(tmp_path):
    m = PerformanceMonitor(output_dir=str(tmp_path), output_checks=True)

    @agent_eval(m, task_type="qa", question_arg="question")
    def run(question):
        return _TYPO_PASSAGE

    run("분기 실적을 검토해줘")
    hg = m.generate_report().extra_metrics["harness_groups"]
    found = output_findings(hg, m.tasks, {"gate_default": 0.7, "gates": {}})
    klex_findings = [f for f in found if f["code"] == "korean_lexicon_advisory"]
    assert len(klex_findings) == 1
    assert klex_findings[0]["severity"] == "warn"
    assert "gate" not in klex_findings[0] or klex_findings[0].get("gate") is None


def test_no_gate_aggregate_reads_korean_lexicon():
    """Structural guarantee behind 'advisory only, never a Gate score' (korean_lexicon.py's own
    docstring): no Gate's aggregation source references the new key at all, so there is no code
    path through which it could move a score — stronger than comparing two runs' scores, which
    could mask a real wiring mistake behind an unrelated confound (e.g. output length)."""
    import inspect

    from agent_evaluator.gates import (
        gate_a_goal,
        gate_b_behavioral,
        gate_c_reliability,
        gate_d_performance,
        gate_e_security,
        gate_f_multiagent,
        gate_g_observability,
    )

    for pkg in (
        gate_a_goal, gate_b_behavioral, gate_c_reliability, gate_d_performance,
        gate_e_security, gate_f_multiagent, gate_g_observability,
    ):
        src = inspect.getsource(pkg.aggregate)
        assert "korean_lexicon" not in src, f"{pkg.__name__}.aggregate references korean_lexicon"
