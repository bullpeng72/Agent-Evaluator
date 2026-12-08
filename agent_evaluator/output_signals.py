"""Output signals for one production output (v1.3.0) — did the agent actually deliver?

Deterministic checks a host used to run on its side before telling the SDK the outcome:

* :func:`failure_reason` — the output is not a delivered result: empty, a generation loop,
  work-in-progress notes / self-talk instead of the result, cut-off markup, off-topic, or only
  asking for information.
* :func:`visible_text` — the text a reader sees for HTML (full documents *and* fragments such as
  a slide deck ``<main><section>…``), so scoring is not diluted by markup.
* :func:`format_constraints` / :func:`check_format` — instructions about the *shape* of the
  result ("10장으로", "3줄로", "표로", "in 5 slides") checked against the output's structure, and
  :func:`format_words` so those words are not expected as *content*.

All functions are pure (no I/O) and language-aware for Korean and English.
"""

from __future__ import annotations

import re
from typing import Any

_HANGUL = re.compile(r"[가-힣]")
_LATIN = re.compile(r"[A-Za-z]")
_TAG = re.compile(r"<[^>]+>")
_SCRIPT_STYLE = re.compile(r"<(script|style)\b.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_FENCE = re.compile(r"```.*?(?:```|\Z)", re.DOTALL)
_BLOCK_TAG = re.compile(
    r"<(?:html|body|main|section|article|div|h[1-6]|p|ul|ol|li|table|tr|td)\b", re.IGNORECASE
)
_SECTION_OPEN = re.compile(r"^[ \t]*<section\b", re.IGNORECASE | re.MULTILINE)
_SECTION_CLOSE = re.compile(r"</section\s*>", re.IGNORECASE)
_SLIDE_SECTION = re.compile(r"<section\b[^>]*>", re.IGNORECASE)
_TABLE_RULE = re.compile(r"^[\s|:\-=+*_#>`]+$")
_SELF_TALK = re.compile(
    r"^\s*(?:\*\*)?(Wait|Hmm+|Actually|Let me|Let's|Now,? let me|Now I|I need to|I think|I'll|"
    r"I will|OK,|Okay,|But wait|Oh,|Alternatively,|On second thought)\b",
    re.IGNORECASE,
)

REPEAT_MIN_LINE = 20
WORK_NOTES_MIN = 3
SELF_TALK_MIN = 5


def _hangul_share(text: str) -> float:
    h, latin = len(_HANGUL.findall(text)), len(_LATIN.findall(text))
    return h / (h + latin) if h + latin else 0.0


def is_markup(text: str | None) -> bool:
    """HTML document or fragment (three or more block tags, starting with a tag)."""
    t = (text or "").lstrip()
    return bool(t) and (
        t.lower().startswith(("<!doctype", "<html"))
        or (t.startswith("<") and len(_BLOCK_TAG.findall(t)) >= 3)
    )


def visible_text(text: str | None) -> str:
    """What a reader sees — markup removed for HTML documents and fragments, else unchanged."""
    if not text or not is_markup(text):
        return text or ""
    return re.sub(r"\s+", " ", _TAG.sub(" ", _SCRIPT_STYLE.sub(" ", text))).strip()


def is_repetition_loop(text: str | None, min_repeats: int = 5) -> bool:
    """A generation loop — one long line (20+ chars, not a table rule) repeated, and most
    lines are duplicates."""
    lines = [
        ln.strip()
        for ln in (text or "").splitlines()
        if len(ln.strip()) >= REPEAT_MIN_LINE and not _TABLE_RULE.match(ln)
    ]
    if len(lines) < 20:
        return False
    counts: dict[str, int] = {}
    for ln in lines:
        counts[ln] = counts.get(ln, 0) + 1
    return max(counts.values()) >= min_repeats and len(counts) / len(lines) < 0.5


def work_notes(text: str | None) -> int:
    """English work-note paragraphs inside a Korean result (outside code and markup)."""
    if not text:
        return 0
    prose = _TAG.sub(" ", _FENCE.sub("\n\n", text))
    blocks = " ".join(_FENCE.findall(text))
    if max(_hangul_share(_TAG.sub(" ", text)), _hangul_share(_TAG.sub(" ", blocks))) < 0.3:
        return 0  # an English result — not notes
    return sum(
        1
        for para in re.split(r"\n\s*\n", prose)
        if len(re.findall(r"[A-Za-z]{2,}", para)) >= 6 and _hangul_share(para) < 0.25
    )


def self_talk(text: str | None) -> int:
    """Paragraphs that start like thinking aloud ("Wait", "Let me", "I think" …), outside code."""
    prose = _FENCE.sub("\n\n", text or "")
    return sum(1 for para in re.split(r"\n\s*\n", prose) if _SELF_TALK.match(para))


def is_work_in_progress(text: str | None) -> bool:
    """The output is the work process (notes and drafts) rather than the result."""
    return work_notes(text) >= WORK_NOTES_MIN or self_talk(text) >= SELF_TALK_MIN


def is_truncated_markup(text: str | None) -> bool:
    """HTML cut off before the end — more ``<section>`` opened than closed, or ``<main>``/``<html>``
    opened at a line start and never closed."""
    if not text:
        return False
    opened = len(_SECTION_OPEN.findall(text))
    if opened and opened > len(_SECTION_CLOSE.findall(text)):
        return True
    for tag in ("main", "html"):
        if re.search(rf"^[ \t]*<{tag}\b", text, re.IGNORECASE | re.MULTILINE) and not re.search(
            rf"</{tag}\s*>", text, re.IGNORECASE
        ):
            return True
    return False


def slide_count(text: str | None) -> int:
    """Slides in an HTML deck — ``<section>`` elements (0 when the output is not markup)."""
    return len(_SLIDE_SECTION.findall(text or "")) if is_markup(text) else 0


# ---- format constraints ------------------------------------------------------------------
_COUNT_SLIDES = re.compile(
    r"(\d{1,3})\s*(?:장|슬라이드|페이지|쪽|slides?|pages?)\b|(\d{1,3})\s*(?:장|슬라이드|페이지|쪽)",
    re.IGNORECASE,
)
_COUNT_LINES = re.compile(r"(\d{1,2})\s*(?:줄|문장|lines?|sentences?)", re.IGNORECASE)
_TABLE_REQ = re.compile(
    r"표\s*로|표\s*형식|표를\s*(?:만들|작성)|(?:in|as)\s+a\s+table|tabular", re.IGNORECASE
)
_FORMAT_WORDS = frozenset(
    {
        "html",
        "슬라이드",
        "발표자료",
        "프레젠테이션",
        "ppt",
        "pptx",
        "덱",
        "페이지",
        "웹페이지",
        "화면",
        "deck",
        "slide",
        "slides",
        "presentation",
        "표로",
        "형식",
        "구성",
        "수준",
        "분량",
        "c-level",
        "level",
    }
)


def format_constraints(request: str | None) -> list[dict[str, Any]]:
    """Shape instructions in a request.

    Each is ``{"kind": "slide_count"|"line_count"|"table", "expected": …,
    "text": matched phrase}``. Content words are not constraints."""
    req = request or ""
    out: list[dict[str, Any]] = []
    m = _COUNT_SLIDES.search(req)
    if m:
        out.append(
            {"kind": "slide_count", "expected": int(m.group(1) or m.group(2)), "text": m.group(0)}
        )
    m = _COUNT_LINES.search(req)
    if m:
        out.append({"kind": "line_count", "expected": int(m.group(1)), "text": m.group(0)})
    m = _TABLE_REQ.search(req)
    if m:
        out.append({"kind": "table", "expected": True, "text": m.group(0)})
    return out


def _line_count(text: str) -> int:
    body = visible_text(text) if is_markup(text) else text
    lines = [ln for ln in body.splitlines() if ln.strip()]
    if len(lines) <= 1:  # one paragraph — count sentences instead
        return len([s for s in re.split(r"(?<=[.!?。])\s+|(?<=다\.)\s*", body) if s.strip()])
    return len(lines)


def _has_block_of(text: str, n: int) -> bool:
    """A section of exactly ``n`` lines under its own heading or blank-line break —
    "3줄 요약" in a
    longer report."""
    body = visible_text(text) if is_markup(text) else text
    for block in re.split(r"\n\s*\n|\n(?=#)", body):
        lines = [ln for ln in block.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
        if len(lines) == n:
            return True
    return False


def _has_table(text: str) -> bool:
    return bool(
        re.search(r"<table\b", text, re.IGNORECASE)
        or re.search(r"^\s*\|.+\|\s*$", text, re.MULTILINE)
    )


def check_format(constraints: list[dict[str, Any]], output: str | None) -> list[dict[str, Any]]:
    """Each constraint with ``actual`` and ``passed``. Slide counts need an exact match; line counts
    allow ±1 (a title line); a table request needs a table."""
    text = output or ""
    results = []
    for c in constraints:
        if c["kind"] == "slide_count":
            actual: Any = slide_count(text)
            ok = actual == c["expected"]
        elif c["kind"] == "line_count":
            actual = _line_count(text)
            ok = abs(actual - c["expected"]) <= 1 or _has_block_of(text, c["expected"])
        else:
            actual = _has_table(text)
            ok = actual
        results.append({**c, "actual": actual, "passed": bool(ok)})
    return results


def format_words(request: str | None) -> set[str]:
    """Words of a request that describe the result's shape, not its content (lower-case)."""
    words = {w.lower() for w in _FORMAT_WORDS}
    for c in format_constraints(request):
        for tok in re.findall(r"[가-힣A-Za-z0-9]+", c["text"]):
            words.add(tok.lower())
    return words


# ---- evidence grounding (figures) ----------------------------------------------------------
_CITATION = re.compile(
    r"\[[^\]]{0,40}#?\d+[^\]]{0,10}\]|\b(?:19|20)\d{2}[-./년]\s*\d{1,2}(?:[-./월]\s*\d{1,2}일?)?"
)
_CLAIM = re.compile(
    r"(?<![\w.])([-+]?\d{1,3}(?:,\d{3})+(?:\.\d+)?|[-+]?\d+(?:\.\d+)?)\s*"
    r"(%|퍼센트|원|만\s*원|억\s*원|만|억|천|조|건|명|개|곳|달러|USD|\$)",
    re.IGNORECASE,
)
_ANY_NUM = re.compile(r"(?<![\w.])[-+]?\d{1,3}(?:,\d{3})+(?:\.\d+)?|(?<![\w.])[-+]?\d+(?:\.\d+)?")


def _numbers(text: str) -> list[float]:
    out = []
    for m in _ANY_NUM.finditer(_CITATION.sub(" ", text or "")):
        try:
            out.append(float(m.group(0).replace(",", "")))
        except ValueError:
            continue
    return out


def _derivable(pool: list[float]) -> set[float]:
    """Numbers one calculation away from the evidence: the numbers themselves, sums, differences,
    products, ratios and percentages of two of them, and the total / mean of all."""
    vals = list(dict.fromkeys(pool))[:60]
    out = set(vals)
    for i, a in enumerate(vals):
        for b in vals[i + 1 :]:
            out |= {a + b, abs(a - b), a * b}
            for x, y in ((a, b), (b, a)):
                if y:
                    out |= {x / y, x / y * 100, (x - y) / y * 100, abs(x - y) / y * 100}
    if vals:
        out |= {sum(pool), sum(pool) / len(pool)}
    return out


def _matches(x: float, candidates: set[float]) -> bool:
    return any(abs(x - v) <= max(0.051, abs(v) * 0.005) for v in candidates)


def unsupported_figures(
    output: str | None, evidence: str | None, request: str | None = None
) -> dict[str, Any] | None:
    """Figures in ``output`` (numbers with a unit — %, 원, 만, 억, 건, 명, $ …) that
    neither appear in the
    evidence / request nor follow from them by one calculation. None when there is no evidence or no
    figure to check. Citation markers (``[청크#49]``) and dates are ignored."""
    if not (evidence or "").strip():
        return None
    pool = _numbers(evidence or "") + _numbers(request or "")
    if not pool:
        return None
    body = _CITATION.sub(" ", visible_text(output))
    claims = []
    for m in _CLAIM.finditer(body):
        try:
            claims.append((float(m.group(1).replace(",", "")), m.group(0).strip()))
        except ValueError:
            continue
    if not claims:
        return None
    known = _derivable(pool)
    missing = list(dict.fromkeys(text for value, text in claims if not _matches(value, known)))
    return {"checked": len(claims), "unsupported": missing}


def figures_contradict_evidence(result: dict[str, Any] | None) -> bool:
    """Two or more distinct unsupported figures, at least a third of those checked."""
    if not result:
        return False
    missing = len(result["unsupported"])
    return missing >= 2 and missing * 3 >= result["checked"]


# ---- conversation context ------------------------------------------------------------------
FOLLOW_UP_MAX_CHARS = 60


def effective_request(
    current: str | None,
    earlier: list[str] | None = None,
    max_follow_up_chars: int = FOLLOW_UP_MAX_CHARS,
) -> str | None:
    """The request an answer should be judged against in a conversation. A short follow-up
    ("C-Level 수준, 10장으로 구성") carries only the shape — the topic is in the earlier message, so
    the nearest different earlier request is put in front of it. ``earlier`` is newest first."""
    cur = (current or "").strip()
    if not cur or len(cur) > max_follow_up_chars:
        return cur or None
    for text in earlier or []:
        prev = (text or "").strip()
        if prev and prev != cur:
            return f"{prev}\n{cur}"
    return cur


# ---- failure ------------------------------------------------------------------------------
FAILURE_REASONS = {
    "empty": "the output is empty",
    "repetition_loop": "the output repeats one line (a generation loop)",
    "work_in_progress": "the output is work notes / thinking aloud, not the result",
    "truncated_markup": "the output was cut off before the end",
    "off_topic": "the output does not mention what was asked",
    "unsupported_figures": "figures in the output do not match the evidence",
}


def failure_reason(
    output: str | None, request: str | None = None, evidence: str | None = None
) -> str | None:
    """Why ``output`` is not a delivered result, or None.

    ``off_topic`` needs a request with three or more content keywords, none of which
    appear in the output; ``unsupported_figures`` needs evidence
    (:func:`figures_contradict_evidence`)."""
    text = (output or "").strip()
    if not text:
        return "empty"
    if is_repetition_loop(text):
        return "repetition_loop"
    if is_work_in_progress(text):
        return "work_in_progress"
    if is_truncated_markup(text):
        return "truncated_markup"
    if request:
        from agent_evaluator.core.trackers.layer1 import (
            request_keywords,  # noqa: PLC0415 — avoid import cycle
        )

        skip = format_words(request)
        keys = [k for k in request_keywords(request) if k.lower() not in skip]
        body = visible_text(text).lower()
        if len(keys) >= 3 and not any(k.lower() in body for k in keys):
            return "off_topic"
    if figures_contradict_evidence(unsupported_figures(text, evidence, request)):
        return "unsupported_figures"
    return None


__all__ = [
    "FAILURE_REASONS",
    "FOLLOW_UP_MAX_CHARS",
    "check_format",
    "effective_request",
    "figures_contradict_evidence",
    "unsupported_figures",
    "failure_reason",
    "format_constraints",
    "format_words",
    "is_markup",
    "is_repetition_loop",
    "is_truncated_markup",
    "is_work_in_progress",
    "self_talk",
    "slide_count",
    "visible_text",
    "work_notes",
]
