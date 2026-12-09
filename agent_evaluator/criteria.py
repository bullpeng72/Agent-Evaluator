"""Acceptance criteria — what an output has to contain, checked without an LLM (v1.5.0).

A request says what someone wants; acceptance criteria say how to tell it is done ("a table of risky
clauses", "SPEC-007 paddle speed limit"). Hosts already have them — a task's own criteria, a stage's
expected output, or the requirement list an earlier step wrote — and a reviewer reads the output
against exactly those.

* :func:`extract_criteria` — requirement items from a requirements document (``SPEC-001``,
  ``REQ-2``,
  ``R3.``, ``FR-4``, table rows with such ids, or a numbered / bulleted list under a requirements
  heading).
* :func:`check_criteria` — per criterion: ``met`` (the output names its id, or has most of its
  content words), ``not_met`` (neither), or ``unknown`` (too few words to judge, or a code output
  where only id references can be checked). Unknown is never counted as missing.

The result is in the stored check shape and **advisory** by default: rules can say "this was not
addressed" with reasonable confidence only for prose; a host should calibrate it against human
verdicts
before using it to block. Every result says "not addressed", never "wrong".
"""

from __future__ import annotations

import re
from typing import Any

MAX_CRITERIA = 40
MET_SHARE = 0.6  # share of a criterion's content words the output must contain
MIN_WORDS = 2  # fewer content words than this → unknown (unless its id is referenced)
PASS_SHARE = 0.8  # share of judged criteria that must be met for the check to pass

_ID = r"(?:SPEC|REQ|FR|NFR|AC|US|R)[-_ ]?\d{1,4}"
_ID_RE = re.compile(rf"(?<![A-Za-z0-9]){_ID}(?![0-9])", re.IGNORECASE)
_ID_LINE = re.compile(
    rf"^\s*(?:[-*>|]\s*)*\**\s*({_ID})\s*\**\s*[.:|)\]—-]*\s*(.*)$", re.IGNORECASE
)
_TABLE_ROW = re.compile(rf"^\s*\|\s*\**\s*({_ID})\s*\**\s*\|\s*([^|]+)\|", re.IGNORECASE)
_HEADING = re.compile(r"^#{1,4}\s*(.+)$")
_REQ_HEADING = re.compile(
    r"요구\s*사항|완료\s*기준|받아들일\s*조건|인수\s*기준|requirements?|acceptance", re.IGNORECASE
)
_LIST_ITEM = re.compile(r"^\s*(?:\d{1,2}[.)]|[-*•])\s+(.{6,})$")
_CLEAN = re.compile(r"[*_`]+")


def _norm_id(raw: str) -> str:
    return re.sub(r"[-_ ]", "-", raw.strip().upper())


# "SPEC-001~026", "REQ-3–REQ-7" — a range names every id in it
# (a production plan wrote "SPEC-001~026")
_RANGE_RE = re.compile(
    r"(?<![A-Za-z0-9])((?:SPEC|REQ|FR|NFR|AC|US|R)[-_ ]?)(\d{1,4})\s*[~–—]\s*"
    r"(?:(?:SPEC|REQ|FR|NFR|AC|US|R)[-_ ]?)?(\d{1,4})(?![0-9])",
    re.IGNORECASE,
)
MAX_RANGE = 200


def mentioned_ids(text: str | None) -> set[str]:
    """Requirement ids ``text`` names, ranges expanded (``SPEC-001~003`` → 001, 002, 003)."""
    found = {_norm_id(x) for x in _ID_RE.findall(text or "")}
    for prefix, start, end in _RANGE_RE.findall(text or ""):
        a, b = int(start), int(end)
        if 0 <= b - a <= MAX_RANGE:
            width = len(start)
            pre = _norm_id(prefix + "0")[:-1]
            found.update(f"{pre}{n:0{width}d}" for n in range(a, b + 1))
    return found


def extract_criteria(text: str | None, max_items: int = MAX_CRITERIA) -> list[dict[str, str]]:
    """Requirement items in ``text`` — ``[{"id", "text"}]`` (``id`` may be ""), in order, at most
    ``max_items``. An id on its own line (``**SPEC-001**``) takes the next non-empty line as its
    text."""
    lines = (text or "").splitlines()
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    pending: str | None = None
    in_req_section = False
    for raw in lines:
        line = raw.rstrip()
        if not line.strip():
            continue
        heading = _HEADING.match(line)
        if heading:
            in_req_section = bool(_REQ_HEADING.search(heading.group(1)))
            pending = None
            continue
        row = _TABLE_ROW.match(line)
        if row and _norm_id(row.group(1)) not in seen:
            cid = _norm_id(row.group(1))
            seen.add(cid)
            out.append({"id": cid, "text": _CLEAN.sub("", row.group(2)).strip()})
            pending = None
        elif (m := _ID_LINE.match(line)) and _norm_id(m.group(1)) not in seen:
            cid = _norm_id(m.group(1))
            seen.add(cid)
            body = _CLEAN.sub("", m.group(2)).strip(" |")
            if body:
                out.append({"id": cid, "text": body})
                pending = None
            else:
                pending = cid
        elif pending is not None:
            out.append({"id": pending, "text": _CLEAN.sub("", line).strip(" |>")})
            pending = None
        elif in_req_section and (item := _LIST_ITEM.match(line)):
            out.append({"id": "", "text": _CLEAN.sub("", item.group(1)).strip()})
        if len(out) >= max_items:
            break
    return out


# requirement boilerplate (EARS "WHEN … THE SYSTEM SHALL …", "must / should") is not content
_BOILERPLATE = frozenset(
    {
        "when",
        "while",
        "where",
        "if",
        "then",
        "the",
        "system",
        "shall",
        "must",
        "should",
        "will",
        "may",
        "and",
        "or",
        "of",
        "to",
        "a",
        "an",
        "is",
        "be",
        "for",
        "with",
        "on",
        "in",
    }
)
_KO_TAILS = (
    "하면",
    "되면",
    "으면",
    "한다",
    "된다",
    "했다",
    "하고",
    "하는",
    "하여",
    "해서",
    "하며",
    "시킨다",
    "시키고",
    "이면",
    "면",
    "함",
    "됨",
)


def _root(word: str) -> str:
    """A Korean word without its particle / ending ("시작되면" → "시작", "공의" → "공의"→"공")."""
    from agent_evaluator.grounding import _stem

    w = _stem(word)
    for tail in _KO_TAILS:
        if w.endswith(tail) and len(w) - len(tail) >= 2:
            return w[: -len(tail)]
    return w


def _content_words(text: str) -> list[str]:
    from agent_evaluator.core.trackers.layer1 import request_keywords

    words = []
    for w in request_keywords(_ID_RE.sub(" ", text)):
        w = w.lower()
        if w in _BOILERPLATE:
            continue
        w = _root(w) if re.search(r"[가-힣]", w) else w
        if len(w) >= 2:
            words.append(w)
    return list(dict.fromkeys(words))


def check_criteria(
    output: str | None,
    criteria: list[str] | list[dict[str, str]] | None,
    *,
    kind: str | None = None,
    pass_share: float = PASS_SHARE,
) -> dict[str, Any]:
    """Check ``output`` against acceptance ``criteria`` (strings, or ``{"id", "text"}`` items).

    Returns the stored check shape: ``{"score", "status", "passed", "not_measured", "advisory",
    "met", "not_met", "unknown", "items": [{"id", "text", "state", "matched"}]}``. ``score`` is
    met / (met + not_met); with nothing judged the check is ``not_measured``. ``kind="code"`` (or
    ``"diff"``) only counts id references — prose words in a criterion say little about code.
    """
    items: list[dict[str, str]] = []
    for c in criteria or []:
        if isinstance(c, dict):
            if str(c.get("text") or c.get("id") or "").strip():
                items.append(
                    {
                        "id": _norm_id(c["id"]) if c.get("id") else "",
                        "text": str(c.get("text") or ""),
                    }
                )
        elif str(c).strip():
            m = _ID_LINE.match(str(c))
            items.append(
                {"id": _norm_id(m.group(1)), "text": m.group(2).strip() or str(c)}
                if m
                else {"id": "", "text": str(c).strip()}
            )
    body = (output or "").lower()
    mentioned = mentioned_ids(output)
    code_like = kind in ("code", "diff")
    judged: list[dict[str, Any]] = []
    for item in items[:MAX_CRITERIA]:
        state, matched = "unknown", []
        if item["id"] and item["id"] in mentioned:
            state = "met"
            matched = [item["id"]]
        elif not code_like:
            words = _content_words(item["text"])
            if len(words) >= MIN_WORDS:
                matched = [w for w in words if w in body]
                state = "met" if len(matched) >= MET_SHARE * len(words) else "not_met"
        judged.append({**item, "state": state, "matched": matched[:6]})
    met = sum(1 for j in judged if j["state"] == "met")
    not_met = sum(1 for j in judged if j["state"] == "not_met")
    unknown = sum(1 for j in judged if j["state"] == "unknown")
    if met + not_met == 0:
        return {
            "score": None,
            "status": "not_measured",
            "passed": False,
            "not_measured": True,
            "advisory": True,
            "met": met,
            "not_met": not_met,
            "unknown": unknown,
            "items": judged,
        }
    score = met / (met + not_met)
    passed = score >= pass_share
    return {
        "score": round(score, 4),
        "status": "pass" if passed else "warn",
        "passed": passed,
        "not_measured": False,
        "advisory": True,
        "met": met,
        "not_met": not_met,
        "unknown": unknown,
        "items": judged,
    }


__all__ = [
    "MAX_CRITERIA",
    "MET_SHARE",
    "PASS_SHARE",
    "check_criteria",
    "extract_criteria",
    "mentioned_ids",
]
