"""
agent_evaluator.language_packs
================================
v1.2 — per-language text rules used by the heuristic evaluators, in one place.

Until v1.1.x each evaluator carried its own word lists (Gate G reasoning markers, the
non-answer cues of the quality evaluator, …), mostly English with a few Korean entries added
after field reports. A :class:`LanguagePack` groups the words one language uses for:

- ``reasoning_markers``  — giving a reason (Gate G explainability: "because", "근거", "원인은")
- ``non_answer_cues``    — asking for input instead of doing the task
  ("please provide", "알려주시면")
- ``claim_terms``        — quoting a tool's outcome ("result", "verdict", "판정", "결과")
- ``advice_cues``        — recommending an action rather than reporting one ("you should", "하세요")

Built-in packs: ``en``, ``ko``, ``ja``. Register more with :func:`register_language_pack`; an
evaluator uses the pack(s) of the text it scores (:func:`detect_languages`) plus English, so
mixed-language answers work.

Example::

    from agent_evaluator.language_packs import LanguagePack, register_language_pack

    register_language_pack(LanguagePack(
        code="de", reasoning_markers=("weil", "daher", "deshalb", "aufgrund"),
        non_answer_cues=("bitte geben sie", "können sie mir sagen"),
        claim_terms=("ergebnis", "prüfung"), advice_cues=("sie sollten",),
        detect=lambda text: " der " in text and " und " in text,
    ))

The word lists are text-processing data — Korean / Japanese entries stay in their language
(SPEC-041 exception (b)).
"""
from __future__ import annotations

import dataclasses
import re
import threading
from typing import Callable

_RE_HANGUL = re.compile(r"[가-힣]")
_RE_KANA = re.compile(r"[ぁ-んァ-ン]")
_RE_ASCII_WORD = re.compile(r"^[a-z][a-z' -]*$")


@dataclasses.dataclass(frozen=True)
class LanguagePack:
    """Text rules of one language.

    Args:
        code: Language code (``"en"``, ``"ko"``, …).
        reasoning_markers: Words / phrases that give a reason.
        non_answer_cues: Phrases that ask the user for input or a choice.
        claim_terms: Nouns used when quoting a tool's outcome.
        advice_cues: Phrases that recommend an action (not a claim that it was done).
        detect: Optional ``text -> bool`` — True when the text is (partly) in this language.
    """

    code: str
    reasoning_markers: tuple[str, ...] = ()
    non_answer_cues: tuple[str, ...] = ()
    claim_terms: tuple[str, ...] = ()
    advice_cues: tuple[str, ...] = ()
    detect: Callable[[str], bool] | None = None


EN = LanguagePack(
    code="en",
    reasoning_markers=(
        "because", "therefore", "since", "thus", "reason", "hence", "due to", "as a result",
        "consequently", "given that", "which means", "so that", "based on",
    ),
    non_answer_cues=(
        "could you provide", "could you share", "could you clarify", "can you clarify",
        "please provide", "please share", "please clarify", "please specify", "let me know which",
        "which option", "which one would you", "would you like me to", "before i can",
        "i need more information", "i need more details", "need more information",
        "need more details", "paste the", "share the full",
    ),
    claim_terms=("result", "results", "verdict", "output", "reports", "shows", "found", "returned"),
    advice_cues=(
        "you should", "you can", "you may", "consider", "try ", "please run", "we recommend",
        "recommended", "before ", "to check", "to verify",
    ),
)

KO = LanguagePack(
    code="ko",
    reasoning_markers=(
        "왜냐하면", "따라서", "그러므로", "근거", "때문", "므로", "이유", "판단", "그래서",
        "원인", "덕분", "따라", "기준으로", "그 결과", "결과적으로", "로 인해", "으로 인해",
        "로 인한", "으로 인한",
    ),
    non_answer_cues=(
        "알려주시면", "알려 주시면", "알려주세요", "알려 주세요", "알려주시겠", "알려 주시겠",
        "제공해 주시면", "제공해주시면", "주시면 바로", "보내주시면", "보내 주시면",
        "말씀해 주시면", "말씀해주시면", "선택해 주세요", "선택해주세요", "골라 주세요",
        "어느 쪽", "어느 경로", "어떤 방식으로 진행", "진행하시겠습니까", "진행할까요",
        "원하시나요",
        "붙여넣어 주세요", "붙여 넣어 주세요", "붙여넣어주세요", "공유해 주세요", "공유해주세요",
        "보내 주세요", "보내주세요",
    ),
    claim_terms=("판정", "결과", "점검 결과", "계산 결과", "확인 결과", "출력", "분석 결과"),
    advice_cues=(
        "하세요", "해 보세요", "해보세요", "하십시오", "해야", "하면", "할 때", "하기 전",
        "하기전", "하려", "할 수", "할수", "해 주", "해주", "할 예정", "하겠", "권장",
    ),
    detect=lambda text: bool(_RE_HANGUL.search(text)),
)

JA = LanguagePack(
    code="ja",
    reasoning_markers=(
        "なぜなら", "したがって", "そのため", "理由", "根拠", "ため", "ので", "から",
    ),
    non_answer_cues=(
        "教えてください", "ご提供ください", "お知らせください", "どちらに", "いただければ",
    ),
    claim_terms=("結果", "判定", "出力"),
    advice_cues=("してください", "すべき", "推奨"),
    detect=lambda text: bool(_RE_KANA.search(text)),
)

_PACKS: dict[str, LanguagePack] = {"en": EN, "ko": KO, "ja": JA}
_LOCK = threading.Lock()


def register_language_pack(pack: LanguagePack, replace: bool = False) -> None:
    """Add (or replace) a language pack.

    Args:
        pack: The pack to register.
        replace: Replace an existing pack with the same code (default: refuse).

    Raises:
        ValueError: The code is taken and ``replace`` is False.
    """
    with _LOCK:
        if pack.code in _PACKS and not replace:
            raise ValueError(f"language pack {pack.code!r} is already registered (replace=True)")
        _PACKS[pack.code] = pack


def get_language_pack(code: str) -> LanguagePack:
    """The registered pack for ``code``.

    Raises:
        KeyError: No pack is registered for ``code``.
    """
    return _PACKS[code]


def language_packs() -> list[LanguagePack]:
    """All registered packs (English first)."""
    with _LOCK:
        return [_PACKS["en"], *[p for c, p in _PACKS.items() if c != "en"]] if "en" in _PACKS \
            else list(_PACKS.values())


def detect_languages(text: str) -> list[str]:
    """Codes of the packs whose ``detect`` matches ``text`` — always includes ``"en"``.

    Example:
        >>> detect_languages("3분기 매출은 because of pricing")
        ['en', 'ko']
    """
    found = ["en"]
    for pack in language_packs():
        if pack.code != "en" and pack.detect is not None and pack.detect(text or ""):
            found.append(pack.code)
    return found


def packs_for(text: str) -> list[LanguagePack]:
    """The packs that apply to ``text`` (English + every detected language)."""
    return [_PACKS[c] for c in detect_languages(text) if c in _PACKS]


def all_words(field: str) -> tuple[str, ...]:
    """Every registered pack's words for ``field`` (e.g. ``"non_answer_cues"``), deduplicated."""
    out: list[str] = []
    for pack in language_packs():
        for w in getattr(pack, field):
            if w not in out:
                out.append(w)
    return tuple(out)


def marker_pattern(markers: tuple[str, ...] | list[str]) -> re.Pattern[str]:
    """A regex matching any of ``markers`` — ASCII words on word boundaries (so "since" does not
    match "sincere"), other scripts as substrings (Korean / Japanese attach particles)."""
    parts = []
    for m in sorted({m.lower() for m in markers if m and m.strip()}, key=len, reverse=True):
        esc = re.escape(m)
        parts.append(rf"\b{esc}\b" if _RE_ASCII_WORD.match(m.strip()) else esc)
    return re.compile("|".join(parts) if parts else r"(?!x)x", re.IGNORECASE)
