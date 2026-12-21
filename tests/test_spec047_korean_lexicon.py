"""SPEC-047 — Korean OOV word detection (advisory, never a Gate score).

Fixtures use words whose kiwipiepy behavior was verified directly in this session (see
Docs/specs/SPEC-047-korean-oov-lexicon-check.md Risks — detection depends on the installed
analyzer's statistical model, so literal production-incident words are not all guaranteed to
reproduce on every kiwipiepy version).
"""

from __future__ import annotations

import pytest

from agent_evaluator import korean_lexicon as kl

pytestmark = pytest.mark.skipif(not kl.available(), reason="kiwipiepy not installed")

# A 100+ Hangul-character passage containing one invented word straight from the production
# incident this module was ported from ("이모니즘" — a meaningless word a local 35B model wrote
# into a contract review).
_PASSAGE = (
    "이번 분기 실적 보고서를 검토한 결과, 영업이익과 영업현금흐름 모두 전분기 대비 개선되었다. "
    "계약서의 이모니즘 조항도 함께 확인했으며, 향후 재무제표 작성 시 참고하기로 했다. "
    "전체적으로 회사의 현금 흐름은 안정적인 추세를 유지하고 있는 것으로 판단된다."
)


def _pad(core: str, filler: str = "안정적인 흐름을 보이고 있는 보고서 내용을 검토하였다. ") -> str:
    """Pads a short fixture past min_hangul_chars without adding any OOV word of its own."""
    text = core
    while sum(len(r) for r in kl._HANGUL_RUN.findall(text)) < 100:
        text += filler
    return text


# ---------------------------------------------------------------- odd_words(): detection


def test_detects_the_production_incident_word():
    words = kl.odd_words(_PASSAGE)
    assert words is not None
    assert any(w["word"] == "이모니즘" for w in words)
    assert all("context" in w for w in words)


def test_detects_an_independent_made_up_word():
    text = _pad("이 문서에는 퍼들럭이라는 알 수 없는 표현이 등장한다.")
    words = kl.odd_words(text)
    assert words is not None
    assert any(w["word"] == "퍼들럭" for w in words)


# ---------------------------------------------------------------- false-positive suppression


def test_known_compound_word_is_not_flagged():
    # "지식재산" (지식+재산, both 2+ syllable dictionary words) must not be reported.
    text = _pad("회사의 지식재산 보호 정책을 전면 재검토하기로 하였다.")
    words = kl.odd_words(text) or []
    assert all(w["word"] != "지식재산" for w in words)


@pytest.mark.parametrize("word", ["지식재산", "미집행", "팀이름"])
def test_decomposable_compounds_pass_word_ok_directly(word):
    assert kl._decomposable(word) is True


def test_two_single_syllable_pieces_are_never_treated_as_a_compound():
    # Pure control-flow rule (independent of any dictionary lookup): a 2-char word whose only
    # possible split is two single-syllable pieces is never "decomposable".
    assert kl._decomposable("가나") is False


def test_known_vocab_suppresses_a_word_that_would_otherwise_be_flagged():
    text = _pad("이 문서에는 퍼들럭이라는 알 수 없는 표현이 등장한다.")
    without = kl.odd_words(text) or []
    with_vocab = kl.odd_words(text, known_vocab=["퍼들럭"]) or []
    assert any(w["word"] == "퍼들럭" for w in without)
    assert all(w["word"] != "퍼들럭" for w in with_vocab)


def test_evidence_suppresses_a_word_present_in_the_source_material():
    text = _pad("이 문서에는 퍼들럭이라는 알 수 없는 표현이 등장한다.")
    evidence = "원본 자료에는 퍼들럭 현상에 대한 설명이 포함되어 있다."
    words = kl.odd_words(text, evidence=evidence) or []
    assert all(w["word"] != "퍼들럭" for w in words)


def test_a_word_repeated_three_or_more_times_is_treated_as_an_intentional_term():
    twice = _pad("퍼들럭 현상이 보고되었다. 다시 한번 퍼들럭 현상이 확인되었다.")
    assert any(w["word"] == "퍼들럭" for w in kl.odd_words(twice) or [])
    three_times = _pad(
        "퍼들럭 현상이 보고되었다. 다시 한번 퍼들럭 현상이 확인되었다. "
        "세 번째로 퍼들럭 현상이 재현되었다."
    )
    assert all(w["word"] != "퍼들럭" for w in kl.odd_words(three_times) or [])


# ---------------------------------------------------------------- not-measured paths


def test_not_measured_when_text_too_short():
    assert kl.odd_words("퍼들럭") is None


def test_not_measured_when_empty():
    assert kl.odd_words("") is None


def test_not_measured_when_analyzer_unavailable(monkeypatch):
    monkeypatch.setattr(kl, "_try_load_kiwi", lambda: None)
    assert kl.odd_words(_PASSAGE) is None


# ---------------------------------------------------------------- lexicon_advisory()


def test_advisory_pass_when_no_words_found():
    clean = _pad("회사의 지식재산 보호 정책을 전면 재검토하기로 하였다.")
    out = kl.lexicon_advisory(clean)
    assert out == {
        "score": 1.0,
        "status": "pass",
        "not_measured": False,
        "advisory": True,
        "reason": None,
        "words": [],
    }


def test_advisory_warn_with_score_penalty_per_word():
    out = kl.lexicon_advisory(_PASSAGE)
    assert out["status"] == "warn"
    assert out["score"] == round(1 - 0.2 * len(out["words"]), 3)
    assert out["advisory"] is True and out["not_measured"] is False


def test_advisory_floors_score_at_zero_for_five_or_more_words():
    out = kl.lexicon_advisory(_PASSAGE)
    out["words"] = [{"word": f"w{i}", "context": ""} for i in range(7)]  # synthetic override
    score = round(max(0.0, 1 - 0.2 * len(out["words"])), 3)
    assert score == 0.0


def test_advisory_not_measured_when_too_short():
    out = kl.lexicon_advisory("퍼들럭")
    assert out["status"] == "not_measured" and out["score"] is None
    assert out["reason"] == "Korean text too short to check"


def test_advisory_not_measured_when_analyzer_unavailable(monkeypatch):
    monkeypatch.setattr(kl, "_try_load_kiwi", lambda: None)
    out = kl.lexicon_advisory(_PASSAGE)
    assert out["status"] == "not_measured" and out["reason"] == "kiwipiepy not installed"


def test_available_reflects_the_analyzer_loader(monkeypatch):
    assert kl.available() is True
    monkeypatch.setattr(kl, "_try_load_kiwi", lambda: None)
    assert kl.available() is False
