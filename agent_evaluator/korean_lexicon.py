"""
agent_evaluator.korean_lexicon
================================
v1.5.1 (SPEC-047) — Korean out-of-vocabulary (OOV) word detection, advisory only.

Ported from a production Korean human/AI work platform, where a local 35B model invented
Hangul-looking words with no real meaning ("이모니즘", "분인 처리", "순현나름") that plain fact
grounding could not catch — the words themselves don't exist, so there is nothing factual to
compare against evidence. See :mod:`agent_evaluator.grounding` for the companion check (a typo
that lands on a *real* word, caught against evidence instead of a dictionary).

Needs the optional ``kiwipiepy`` morphological analyzer — the same soft dependency
``use_korean_tokenizer`` already uses (``pip install "agent-evaluator[korean]"``). Without it, or
on text too short to give the analyzer context, every function here reports "not measured" rather
than a false "clean" reading.

Detects only a Hangul word the analyzer calls out-of-vocabulary that is not: a known compound of
dictionary words, a dictionary word plus a particle/ending, repeated 3+ times in the same text (an
intentional term), or inside a word the caller already allows (``known_vocab``) or that also
appears in supplied ``evidence``.

Never feeds a Gate score — advisory only, exactly as the production platform this was ported from
keeps it out of pass/fail judgment.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Iterable
from typing import Any

from agent_evaluator.core.trackers.layer1 import _try_load_kiwi

_HANGUL_WORD = re.compile(r"^[가-힣]{2,}$")
_HANGUL_RUN = re.compile(r"[가-힣]+")
_MIN_HANGUL_CHARS_DEFAULT = 100
_REPEAT_AS_TERM = 3  # a word repeated this many times in one text is an intentional term
MAX_WORDS_DEFAULT = 10

# Single-syllable compound pieces a dictionary lookup alone won't resolve.
_PREFIX = set("미비재무당총오직반초신구전후부대소고저역탈피")
_SUFFIX = set("식율률성화적별팀간금비량액자형제류표용상하내외권층")
# Particles / endings to strip before re-checking the remaining stem (longest first).
_ENDINGS = tuple(
    sorted(
        [
            "의",
            "이",
            "가",
            "을",
            "를",
            "은",
            "는",
            "에",
            "에서",
            "로",
            "으로",
            "과",
            "와",
            "도",
            "만",
            "인",
            "이다",
            "입니다",
            "합니다",
            "니다",
            "에게",
            "께",
            "까지",
            "부터",
            "처럼",
            "보다",
            "이나",
            "나",
            "란",
            "라는",
            "이라는",
            "하는",
            "하고",
            "하여",
            "해",
            "한",
            "된",
            "되는",
            "적",
            "들",
            "기",
            "함",
            "됨",
        ],
        key=len,
        reverse=True,
    )
)


def available() -> bool:
    """Whether the optional kiwipiepy analyzer loaded (soft dependency, warns once if absent)."""
    return _try_load_kiwi() is not None


def _tokens(text: str) -> list[Any]:
    kiwi = _try_load_kiwi()
    return list(kiwi.tokenize(text)) if kiwi is not None and text else []


@functools.lru_cache(maxsize=50_000)
def _known(word: str) -> bool:
    """A dictionary word — analyzes as exactly one morpheme, and not out-of-vocabulary."""
    toks = _tokens(word)
    return len(toks) == 1 and not toks[0].oov and toks[0].form == word


def _part_ok(part: str, one_syllable: set[str]) -> bool:
    return _known(part) or (len(part) == 1 and part in one_syllable)


@functools.lru_cache(maxsize=50_000)
def _decomposable(word: str) -> bool:
    """A compound of two or more dictionary pieces — at least one piece must be 2+ syllables."""
    for i in range(1, len(word)):
        a, b = word[:i], word[i:]
        if len(a) == 1 and len(b) == 1:
            continue
        if _part_ok(a, _PREFIX) and _part_ok(b, _SUFFIX):
            return True
        if len(a) >= 2 and _known(a) and len(b) >= 3 and _decomposable(b):
            return True
    return False


def _strip_endings(word: str) -> list[str]:
    return [word[: -len(e)] for e in _ENDINGS if word.endswith(e) and len(word) > len(e)]


def _word_ok(word: str, vocab: frozenset[str] | set[str]) -> bool:
    if word in vocab or _known(word) or _decomposable(word):
        return True
    # Only stems of 2+ syllables are checked — stripping "인" off "분인" would leave "분" (a
    # dictionary word) and let the invented word through.
    return any(
        len(st) >= 2 and (st in vocab or _known(st) or _decomposable(st))
        for st in _strip_endings(word)
    )


def _vocab_from(text: str) -> tuple[set[str], set[str]]:
    """(OOV morphemes, words-with-particles-stripped) used in ``text`` — treated as known."""
    oov = {t.form for t in _tokens(text) if t.oov and _HANGUL_WORD.match(t.form)}
    runs: set[str] = set()
    for run in _HANGUL_RUN.findall(text):
        if len(run) >= 2:
            runs.add(run)
            runs.update(st for st in _strip_endings(run) if len(st) >= 2)
    return oov, runs


def odd_words(
    text: str,
    *,
    known_vocab: Iterable[str] = (),
    evidence: str | None = None,
    min_hangul_chars: int = _MIN_HANGUL_CHARS_DEFAULT,
    max_words: int = MAX_WORDS_DEFAULT,
) -> list[dict[str, str]] | None:
    """Hangul words the analyzer calls out-of-vocabulary that nothing else here explains.

    Args:
        text: The text to check.
        known_vocab: Words the caller already allows (domain terms, proper nouns, loanwords) —
            checked at both the morpheme and whole-word level.
        evidence: Source text the words are also allowed to come from (grounds a word that is
            "invented" to the dictionary but genuinely present in what the agent was given).
        min_hangul_chars: Below this many Hangul characters in ``text``, not measured (too little
            context — more false positives than real findings).
        max_words: Stop after this many findings.

    Returns:
        ``[{"word", "context"}, ...]`` (at most ``max_words``), or ``None`` when the analyzer is
        unavailable or ``text`` has too few Hangul characters — never a false "clean" reading.
    """
    if not text:
        return None
    hangul_total = sum(len(r) for r in _HANGUL_RUN.findall(text))
    if hangul_total < min_hangul_chars or not available():
        return None
    vocab = set(known_vocab)
    e_oov, e_runs = _vocab_from(evidence or "")
    vocab |= e_oov
    runs = set(known_vocab) | e_runs
    tokens = _tokens(text)
    counts: dict[str, int] = {}
    for t in tokens:
        if t.oov:
            counts[t.form] = counts.get(t.form, 0) + 1
    found: list[dict[str, str]] = []
    seen: set[str] = set()
    for t in tokens:
        word = t.form
        if not t.oov or not _HANGUL_WORD.match(word) or word in seen:
            continue
        seen.add(word)
        if counts.get(word, 0) >= _REPEAT_AS_TERM or _word_ok(word, vocab):
            continue
        # The Hangul word (eojeol) this morpheme sits inside — allowed if the whole word (or its
        # stem with particles stripped) is already known ("파이프라인" -> "파이프라" + "인").
        start, end = t.start, t.start + t.len
        while start > 0 and "가" <= text[start - 1] <= "힣":
            start -= 1
        while end < len(text) and "가" <= text[end] <= "힣":
            end += 1
        eojeol = text[start:end]
        if eojeol in runs or any(st in runs for st in _strip_endings(eojeol)):
            continue
        context = text[max(0, start - 15) : min(len(text), end + 15)].replace("\n", " ").strip()
        found.append({"word": word, "context": context})
        if len(found) >= max_words:
            break
    return found


def lexicon_advisory(
    text: str,
    *,
    known_vocab: Iterable[str] = (),
    evidence: str | None = None,
) -> dict[str, Any]:
    """An advisory (never a Gate score) report of suspiciously invented Korean words.

    Returns:
        ``{"score", "status", "not_measured", "advisory": True, "reason", "words"}`` — ``score``
        drops 0.2 per word found (floored at 0.0), ``status`` is ``"pass"``/``"warn"`` when
        measured, else ``"not_measured"`` with ``reason`` set and ``score`` ``None``.
    """
    if not available():
        return {
            "score": None,
            "status": "not_measured",
            "not_measured": True,
            "advisory": True,
            "reason": "kiwipiepy not installed",
            "words": [],
        }
    words = odd_words(text, known_vocab=known_vocab, evidence=evidence)
    if words is None:
        return {
            "score": None,
            "status": "not_measured",
            "not_measured": True,
            "advisory": True,
            "reason": "Korean text too short to check",
            "words": [],
        }
    return {
        "score": round(max(0.0, 1 - 0.2 * len(words)), 3),
        "status": "warn" if words else "pass",
        "not_measured": False,
        "advisory": True,
        "reason": None,
        "words": words,
    }
