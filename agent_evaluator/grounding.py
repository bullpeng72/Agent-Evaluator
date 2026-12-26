"""Evidence grounding — figures, quotes and terms checked against the evidence, no LLM (v1.3.2).

Ported from a production Korean human/AI work platform, where these checks ran on the host side
(2026-11-23 … 12-08 field measurements). Every check says *"not reproduced by the evidence"*, never
"wrong" — a person decides.

1. **Figures** (:func:`unsupported_claims`, :func:`figures_check`) — percentages (%, %p, 퍼센트)
   anywhere, and amounts with a unit (만·백만·천만·억·조, optional 원) in sentences about change or
   comparison. A figure is supported when it is in the evidence or follows from two evidence numbers
   by one ratio (a÷b×100) / change rate (|a−b|÷b×100); %p allows the difference |a−b|; amounts allow
   the difference (and the sum in "합계·총" sentences). "약" (about) allows 2%. Too few or too many
   evidence numbers → not measured (chance matches) — it prefers missing to guessing.
2. **Quotes** (:func:`quote_grounding`) — quoted sentences (15+ chars) next to a citation marker
   ("…라고", "에 따르면", "출처") must appear in the evidence.
3. **Terms** (:func:`term_consistency`) — a word one syllable off an evidence word in the same
   context ("1분기 착수" → "1분 착수", "발표 노트" → "발포 노트").
4. :func:`garbled_terms` — words a rewrite garbled while copying ("순현금흐름" → "순현나름").
"""

from __future__ import annotations

import re
import unicodedata
from itertools import permutations

# ---------------------------------------------------------------- 1. figures

# 근거 숫자가 이보다 많으면 조합 수가 커져 우연히 맞는 값이 많아진다 — 검사를 건너뛴다.
MAX_EVIDENCE_NUMBERS = 60
_MAX_CLAIMS_TO_REPAIR = 6

_FENCE_RE = re.compile(r"```.*?(?:```|\Z)", re.DOTALL)
_PERCENT_RE = re.compile(
    r"([+\-−]?\d{1,3}(?:,\d{3})*(?:\.\d+)?|[+\-−]?\d+(?:\.\d+)?)\s*(%p|%포인트|%|퍼센트)"
)
_NUMBER_RE = re.compile(
    r"(?<![\w.])[+\-−]?\d{1,3}(?:,\d{3})+(?:\.\d+)?|(?<![\w.,])[+\-−]?\d+(?:\.\d+)?"
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?。])\s+|\n+")
# 금액(2026-11-29) — 숫자 + 단위(천만·백만은 만보다 먼저). '원'은 선택.
_AMOUNT_UNITS = {"조": 1e12, "억": 1e8, "천만": 1e7, "백만": 1e6, "만": 1e4}
_AMOUNT_RE = re.compile(
    r"(?<![\w.])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*(천만|백만|조|억|만)(?:\s*원)?"
)
_CHANGE_WORDS_RE = re.compile(
    r"증가|감소|상승|하락|차이|늘|줄|많|적|초과|미달|높|낮|개선|악화|성장"
)
_SUM_WORDS_RE = re.compile(r"합계|합쳐|총")


def _to_float(raw: str) -> float:
    return float(raw.replace(",", "").replace("−", "-"))


def _decimals(raw: str) -> int:
    raw = raw.replace(",", "")
    return len(raw.split(".", 1)[1]) if "." in raw else 0


def evidence_numbers(evidence: str) -> list[float]:
    """근거 자료의 숫자(중복 제거). 연도처럼 보이는 정수(1900~2100)와 0은 뺀다."""
    seen: list[float] = []
    for m in _NUMBER_RE.finditer(evidence or ""):
        try:
            v = abs(_to_float(m.group(0)))
        except ValueError:
            continue
        if v == 0 or (v.is_integer() and 1900 <= v <= 2100):
            continue
        if v not in seen:
            seen.append(v)
    return seen


def percent_claims(text: str) -> list[dict]:
    """결과물의 퍼센트 수치(코드 블록 밖) — 값·표시 자릿수·"약" 여부·%p 여부·들어 있는 문장."""
    body = _FENCE_RE.sub(" ", text or "")
    claims: list[dict] = []
    for sentence in _SENTENCE_SPLIT_RE.split(body):
        for m in _PERCENT_RE.finditer(sentence):
            raw = m.group(1)
            claims.append(
                {
                    "value": abs(_to_float(raw)),
                    "decimals": _decimals(raw),
                    "approx": "약" in sentence[max(0, m.start() - 4) : m.start()],
                    "point": m.group(2) in ("%p", "%포인트"),
                    "text": m.group(0),
                    "sentence": sentence.strip(),
                }
            )
    return claims


def _amounts(text: str) -> list[tuple[float, str, int, int, int]]:
    """(원 단위 값, 원문, 표시 자릿수, 단위 크기, 위치)."""
    out: list[tuple[float, str, int, int, int]] = []
    prev_end = -1
    for m in _AMOUNT_RE.finditer(text or ""):
        try:
            unit = _AMOUNT_UNITS[m.group(2)]
            value = _to_float(m.group(1)) * unit
        except (ValueError, KeyError):
            continue
        # "1억 2천만 원"처럼 큰 단위 뒤에 작은 단위가 이어지면 한 금액으로 합친다
        # (따로 읽으면 맞는 차이를 틀렸다고 본다).
        if (
            out
            and prev_end >= 0
            and not (text or "")[prev_end : m.start()].strip()
            and unit < out[-1][3]
            and not out[-1][1].rstrip().endswith("원")
        ):
            v0, raw0, _dec0, _unit0, pos0 = out[-1]
            out[-1] = (v0 + value, raw0 + " " + m.group(0), _decimals(m.group(1)), int(unit), pos0)
        else:
            out.append((value, m.group(0), _decimals(m.group(1)), int(unit), m.start()))
        prev_end = m.end()
    return out


def evidence_amounts(evidence: str) -> list[float]:
    seen: list[float] = []
    for v, *_ in _amounts(evidence):
        if v and v not in seen:
            seen.append(v)
    return seen


def amount_claims(text: str) -> list[dict]:
    """변화·비교를 말하는 문장의 단위 금액(코드 블록 밖)."""
    body = _FENCE_RE.sub(" ", text or "")
    claims: list[dict] = []
    for sentence in _SENTENCE_SPLIT_RE.split(body):
        if not _CHANGE_WORDS_RE.search(sentence):
            continue
        for value, raw, decimals, unit, pos in _amounts(sentence):
            claims.append(
                {
                    "kind": "amount",
                    "value": value,
                    "decimals": decimals,
                    "unit": unit,
                    "approx": "약" in sentence[max(0, pos - 4) : pos],
                    "sum_ok": bool(_SUM_WORDS_RE.search(sentence)),
                    "text": raw,
                    "sentence": sentence.strip(),
                }
            )
    return claims


def _amount_supported(claim: dict, amounts: list[float]) -> bool:
    v = claim["value"]
    tol = 0.5 * 10 ** (-claim["decimals"]) * claim["unit"] + 1e-6
    if claim["approx"]:
        tol = max(tol, 0.02 * v)
    pool = list(amounts) + [abs(a - b) for a, b in permutations(amounts, 2)]
    if claim["sum_ok"]:
        pool += [a + b for a, b in permutations(amounts, 2)]
    return any(abs(c - v) <= tol for c in pool)


def _candidates(nums: list[float]) -> tuple[list[float], list[float]]:
    """(일반 % 후보, %p 후보) — 둘 다 근거 숫자 자체를 포함한다."""
    ratios: list[float] = list(nums)
    diffs: list[float] = list(nums)
    for a, b in permutations(nums, 2):
        ratios.append(a / b * 100)
        ratios.append(abs(a - b) / b * 100)
        diffs.append(abs(a - b))
    return ratios, diffs


def _matches(claim: dict, cands: tuple[list[float], list[float]]) -> bool:
    ratios, diffs = cands
    pool = diffs if claim["point"] else ratios
    v = claim["value"]
    tol = 0.5 * 10 ** (-claim["decimals"]) + 1e-9
    if claim["approx"]:
        tol = max(tol, 0.02 * v)
    return any(abs(c - v) <= tol for c in pool)


def _measurable_amounts(text: str, evidence: str) -> tuple[list[dict], list[float]] | None:
    claims = amount_claims(text)
    if not claims:
        return [], []
    amounts = evidence_amounts(evidence)
    if len(amounts) < 2 or len(amounts) > MAX_EVIDENCE_NUMBERS:
        return None
    return claims, amounts


def unsupported_claims(text: str, evidence: str) -> list[dict] | None:
    """근거 자료로 재현되지 않는 퍼센트·금액 수치 목록.

    결과물에 있는 종류를 하나도 검사할 수 없으면(근거 숫자가 너무 적거나
    많음) `None` — 빈 목록(전부 근거 있음)과 구분한다."""
    parts: list[list[dict] | None] = []
    claims = percent_claims(text)
    if claims:
        nums = evidence_numbers(evidence)
        if 2 <= len(nums) <= MAX_EVIDENCE_NUMBERS:
            cands = _candidates(nums)
            parts.append([c for c in claims if not _matches(c, cands)])
        else:
            parts.append(None)
    amt = _measurable_amounts(text, evidence)
    if amt is None:
        parts.append(None)
    elif amt[0]:
        parts.append([c for c in amt[0] if not _amount_supported(c, amt[1])])
    if not parts:
        return []
    measured = [p for p in parts if p is not None]
    return [c for p in measured for c in p] if measured else None


def checked_count(text: str, evidence: str) -> int:
    """검사한 수치 개수 — 퍼센트 전부 + (검사할 수 있으면) 변화 문장의 금액."""
    amt = _measurable_amounts(text, evidence)
    return len(percent_claims(text)) + (len(amt[0]) if amt else 0)


def figures_check(text: str, evidence: str) -> dict:
    """Figures (percentages, and amounts in change / comparison sentences) not reproduced by the
    evidence: ``{"score", "status": "pass"|"warn"|"not_measured", "passed", "not_measured",
    "checked",
    "unsupported": [{"text", "sentence"}]}``."""
    bad = unsupported_claims(text, evidence)
    total = checked_count(text, evidence)
    if bad is None or total == 0:
        return {
            "score": None,
            "status": "not_measured",
            "passed": True,
            "not_measured": True,
            "checked": total,
            "unsupported": [],
        }
    score = round(1 - len(bad) / total, 3)
    return {
        "score": score,
        "status": "pass" if not bad else "warn",
        "passed": not bad,
        "not_measured": False,
        "checked": total,
        "unsupported": [{"text": c["text"], "sentence": c["sentence"][:200]} for c in bad[:10]],
    }


# ------------------------------------------------------------- 2–4. quotes and terms

MIN_QUOTE_CHARS = 15
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_QUOTE_RE = re.compile(
    f'“([^”]{{{MIN_QUOTE_CHARS},}})”|"([^"\n]{{{MIN_QUOTE_CHARS},}})"|「([^」]{{{MIN_QUOTE_CHARS},}})」|『([^』]{{{MIN_QUOTE_CHARS},}})』'
)
_CITE_AFTER_RE = re.compile(
    r"^\s*\)?\s*(?:\(?[^()\n]{0,20}\)?\s*)?(?:(?:이)?라고|라는|이라는|고\s*(?:밝|명시|적|썼|했|말|언급|기재|규정)|"
    r"\(?\s*(?:출처|원문|인용|p\.\s*\d|쪽))"
)
_CITE_BEFORE_RE = re.compile(
    r"(?:에\s*따르면|에서는|에는|원문(?:은|에)?|출처|인용|명시|규정|조항|기재)[^\n]{0,25}$"
)
_WORD_RE = re.compile(r"[0-9]*[가-힣]+")
_PARTICLES = sorted(
    [
        "은",
        "는",
        "이",
        "가",
        "을",
        "를",
        "의",
        "에",
        "에서",
        "으로",
        "로",
        "와",
        "과",
        "도",
        "만",
        "까지",
        "부터",
        "에게",
        "께",
        "보다",
        "처럼",
        "이다",
        "입니다",
        "이며",
        "으로서",
        "로서",
        "에는",
        "에서는",
        "과의",
        "와의",
    ],
    key=len,
    reverse=True,
)


def _prose(text: str) -> str:
    return _INLINE_CODE_RE.sub(" ", _FENCE_RE.sub("\n", text or ""))


def _norm(text: str) -> str:
    """비교용 — 공백·문장부호·따옴표 차이를 없앤다."""
    t = unicodedata.normalize("NFKC", text or "")
    return re.sub(r"[\s\W_]+", "", t).lower()


# ------------------------------------------------------------------ 1. 인용 근거


def citation_quotes(text: str) -> list[str]:
    prose = _prose(text)
    found: list[str] = []
    for m in _QUOTE_RE.finditer(prose):
        quote = next(g for g in m.groups() if g).strip()
        if not re.search(r"[가-힣A-Za-z]", quote):
            continue
        after = prose[m.end() : m.end() + 40]
        before = prose[max(0, m.start() - 40) : m.start()]
        if _CITE_AFTER_RE.match(after) or _CITE_BEFORE_RE.search(before):
            if quote not in found:
                found.append(quote)
    return found


def _quote_supported(quote: str, evidence_norm: str) -> bool:
    # 중략("…", "...")이 있으면 조각마다 확인한다.
    pieces = [p for p in re.split(r"…|\.\.\.|\(중략\)|\[중략\]", quote) if len(_norm(p)) >= 4]
    return bool(pieces) and all(_norm(p) in evidence_norm for p in pieces)


def quote_grounding(text: str, evidence: str | None) -> dict:
    quotes = citation_quotes(text)
    if not quotes or not (evidence or "").strip():
        return {
            "score": None,
            "status": "not_measured",
            "passed": True,
            "not_measured": True,
            "checked": len(quotes),
            "unsupported": [],
        }
    ev = _norm(evidence or "")
    bad = [q for q in quotes if not _quote_supported(q, ev)]
    return {
        "score": round(1 - len(bad) / len(quotes), 3),
        "status": "pass" if not bad else "warn",
        "passed": not bad,
        "not_measured": False,
        "checked": len(quotes),
        "unsupported": [{"text": q[:200]} for q in bad[:10]],
    }


# --------------------------------------------------------------- 2. 용어 일관성


def _stem(word: str) -> str:
    for p in _PARTICLES:
        # v1.5.0: a two-syllable particle also comes off a one-syllable noun
        # ("값으로" → "값", was "값으")
        if word.endswith(p) and len(word) - len(p) >= (1 if len(p) >= 2 else 2):
            return word[: -len(p)]
    return word


def _words(text: str) -> list[str]:
    return [_stem(w) for w in _WORD_RE.findall(_prose(text))]


# 끝 음절이 이 글자들끼리 다르거나 빠진 것은 어미·조사 차이
# (배상한다/배상한다고, 한다/했다)라 오탈자로 보지 않는다.
_ENDING_SYLLABLES = set("고다며요서면도만를을은는이가에의로와과께며게지네죠야여요든데라")


# v1.5.0 — derivations, not typos. Measured on a production pipeline (2026-12-09): all 7 "term
# differs" warnings on three design / plan / code documents were false; 6 were one of these —
# 지정↔미지정, 지원↔미지원, 실행↔재실행 (prefix), 독립↔독립적, 실행↔실행되 (suffix),
# 분해↔분리해 (a verb form). The 7th (반사↔발사) is two real words; rules cannot tell them apart.
#
# v1.5.4 — 들어↔만들어 (HAIR-Platform production pipeline, 2026-12-25: a contract-review stage
# flagged "들어" as a typo of "만들어" and told the agent to "unify" them — both are ordinary,
# unrelated Korean words that happen to share the character-level "drop one syllable" pattern this
# rule looks for. Not a true prefix derivation (만들다 "make" isn't 만 + 들다 "lift/enter"), but
# adding 만 here accepts the same false-negative trade-off the rest of this set already makes.
_PREFIXES = set("미재비무불반부전총신구초탈만")
_SUFFIXES = set("적화성해되된됨히상별용들식형님")
_VERB_FORM_LAST = set("해했되된됨하한함")


def _derivation(found: str, expected: str) -> bool:
    """``expected`` is ``found`` with a prefix / suffix syllable, or a verb form (related word)."""
    if len(expected) == len(found) + 1:
        if expected[1:] == found and expected[0] in _PREFIXES:
            return True
        if expected[:-1] == found and expected[-1] in _SUFFIXES:
            return True
    if len(found) == len(expected) + 1:
        if found[1:] == expected and found[0] in _PREFIXES:
            return True
        if found[:-1] == expected and found[-1] in _SUFFIXES:
            return True
    return expected[-1:] in _VERB_FORM_LAST or found[-1:] in _VERB_FORM_LAST


def _one_syllable_off(found: str, expected: str) -> bool:
    if found == expected or len(expected) < 2 or len(found) < 1:
        return False
    if _derivation(found, expected):
        return False
    if len(expected) == len(found) + 1:  # 한 음절 빠짐
        positions = [i for i in range(len(expected)) if expected[:i] + expected[i + 1 :] == found]
        return any(
            not (i == len(expected) - 1 and expected[i] in _ENDING_SYLLABLES) for i in positions
        )
    if len(expected) == len(found) and len(found) >= 2:  # 한 음절 바뀜(한글 음절끼리만)
        diff = [i for i in range(len(found)) if found[i] != expected[i]]
        if len(diff) != 1:
            return False
        i = diff[0]
        if not ("가" <= found[i] <= "힣" and "가" <= expected[i] <= "힣"):
            return False
        if (
            i == len(found) - 1
            and found[i] in _ENDING_SYLLABLES
            and expected[i] in _ENDING_SYLLABLES
        ):
            return False
        # 바뀐 음절은 첫소리가 같아야 한다(발포/발표 — ㅍ).
        # 실측: 첫소리가 다른 쌍(결정/결론·위치/수치·
        # 집행률/실행률)은 거의 다 서로 다른 정상 낱말이었다.
        return _choseong(found[i]) == _choseong(expected[i])
    return False


def _choseong(syllable: str) -> int:
    return (ord(syllable) - 0xAC00) // 588


# 용언 조각(어간+어미 일부) — 조사를 떼고 남은 "크므"·"주므"·"하나"·"않으면" 같은 조각은
# 낱말 비교에서 뺀다
# (실측 오탐의 대부분). 명사 위주로 본다.
_VERBAL_LAST = set("므고하한히게지면며다서요니나던된될할함됨운린른는인음임")


def _comparable(word: str) -> bool:
    hangul = re.sub(r"[0-9]", "", word)
    if not hangul:
        return False
    if len(hangul) < 2 and not word[:1].isdigit():
        return False
    return hangul[-1] not in _VERBAL_LAST


def _meaningful_neighbor(word: str) -> bool:
    return len(re.sub(r"[0-9]", "", word)) >= 2


# v1.3.4: everyday business words that are complete on their own — not a longer evidence word with a
# syllable lost ("분기" is not "전분기" broken; "전기 대비" is the accounting "prior period").
# Measured on a production golden report (2026-12-08): both raised a false "term differs" warning.
_COMMON_TERMS = frozenset({
    "분기", "반기", "전기", "당기", "차기", "전년", "금년", "내년",
    "전월", "당월", "익월", "연간", "월간", "주간", "일간", "연도",
    "회계", "예산", "실적", "목표", "매출", "비용", "이익", "손실",
    # v1.5.5 — 법리/법률 (HAIR-Platform production pipeline, 2026-12-26: 계약서 검토 단계에서 "법리"를
    # "법률"의 오기로 보고 통일하라고 지시했다 — 같은 길이·같은 첫소리(ㄹ)라 `_one_syllable_off()`에
    # 걸렸지만, 둘은 "반사/발사"처럼 전혀 다른 뜻의 정상 낱말이다(법리=법 해석·논리, 법률=법령 자체).
    # 양방향으로 다 걸릴 수 있어 둘 다 넣는다.
    "법리", "법률",
})


def term_suspects(text: str, evidence: str | None) -> list[dict] | None:
    """(찾은 낱말, 근거의 낱말, 문맥) 목록. 근거에 한국어가 거의 없으면 None(검사 불가)."""
    ev_words = _words(evidence or "")
    if len(ev_words) < 20:
        return None
    vocab = set(ev_words)
    # 근거 낱말의 앞뒤 낱말(문맥 짝)
    neighbors: dict[str, set[str]] = {}
    for i, w in enumerate(ev_words):
        if not _comparable(w):
            continue
        ctx = neighbors.setdefault(w, set())
        if i > 0 and _meaningful_neighbor(ev_words[i - 1]):
            ctx.add("<" + ev_words[i - 1])
        if i + 1 < len(ev_words) and _meaningful_neighbor(ev_words[i + 1]):
            ctx.add(">" + ev_words[i + 1])
    out_words = _words(text)
    suspects: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for i, w in enumerate(out_words):
        if w in vocab or w in _COMMON_TERMS or not _comparable(w):
            continue
        ctx = set()
        if i > 0 and _meaningful_neighbor(out_words[i - 1]):
            ctx.add("<" + out_words[i - 1])
        if i + 1 < len(out_words) and _meaningful_neighbor(out_words[i + 1]):
            ctx.add(">" + out_words[i + 1])
        for cand, cand_ctx in neighbors.items():
            if (w, cand) in seen or not _one_syllable_off(w, cand):
                continue
            # 3음절 이상 낱말에서 한 음절이 빠진 경우(인건비→건비)는 다른 정상 낱말일 가능성이
            # 낮아 문맥 없이도
            # 표시한다(실측: 표 칸 "IT인프라(−30백만 원)·건비(−20백만"는 앞뒤 낱말이 근거와 달랐다).
            # 끝 음절이 빠진 경우(검증식→검증, 사용자→사용, 경로용→경로)는 접미사를 뗀 정상
            # 낱말이라 이 예외에서 뺀다.
            dropped_long = (
                len(cand) == len(w) + 1
                and len(re.sub(r"[0-9]", "", cand)) >= 3
                and not cand.startswith(w)
            )
            if not dropped_long and not (ctx & cand_ctx):
                continue
            seen.add((w, cand))
            left = out_words[i - 1] + " " if i > 0 else ""
            right = " " + out_words[i + 1] if i + 1 < len(out_words) else ""
            suspects.append({"found": w, "expected": cand, "context": f"{left}{w}{right}"})
    return suspects


# ----------------------------------------------- 3. 수정안의 깨진 낱말(부분 재작성 전용)

# 용언 어미를 떼고 어근만 비교한다("좌우하며"→"좌우", "증가했다"→"증가").
_VERB_TAILS = sorted(
    [
        "하며",
        "하고",
        "하는",
        "하여",
        "하다",
        "한다",
        "했다",
        "해서",
        "하면",
        "하지",
        "할",
        "한",
        "해",
        "되며",
        "되고",
        "되는",
        "된다",
        "됐다",
        "되어",
        "돼",
        "시켜",
        "시킨다",
        "시키는",
    ],
    key=len,
    reverse=True,
)


def _root(word: str) -> str:
    w = _stem(word)
    for tail in _VERB_TAILS:
        if w.endswith(tail) and len(w) - len(tail) >= 2:
            return w[: -len(tail)]
    return w


def garbled_terms(original: str, proposed: str, document: str) -> list[dict]:
    """부분 재작성 수정안에서 원문 낱말을 옮기다 깨뜨린 것으로 보이는 낱말.

    2026-11-24 실측: 로컬 모델이 "순현금흐름"→"순현나름", "좌우하며"→"우우하며"로 옮겼다.
    문서 어디에도 없는 새 낱말이 원문 구간의 낱말과 거의 같으면 표시한다 — 다시 쓰면서
    새로 들어온 정상 낱말은 원문 낱말과 닮지 않아 걸리지 않는다."""
    import difflib

    doc_words = _WORD_RE.findall(_prose(document))
    known = {_stem(w) for w in doc_words} | {_root(w) for w in doc_words}
    orig = {_stem(w) for w in _WORD_RE.findall(_prose(original))}
    doc_stems = {_stem(w) for w in doc_words}
    found: list[dict] = []
    seen: set[str] = set()
    for w in _WORD_RE.findall(_prose(proposed)):
        s = _stem(w)
        # 2음절 이하는 비슷한 정상 낱말이 너무 많다(실측 오탐: 내용/내역·부진/부서·원의/원이).
        if len(re.sub(r"[0-9]", "", s)) < 3 or s in known or _root(s) in known or s in seen:
            continue
        # 한 글자만 다른 쌍은 고친 구간의 낱말과만, 4음절 이상 닮은 쌍은 문서 전체 낱말과 비교한다
        # (실측: "순현나름"의 원래 낱말 "순현금흐름"은 고친 구간이 아니라 문서 다른 곳에 있었다).
        for o in orig | doc_stems:
            if len(re.sub(r"[0-9]", "", o)) < 3 or abs(len(o) - len(s)) > 1:
                continue
            if o in s or s in o:  # 합성어(현금흐름→순현금흐름)는 정상
                continue
            same_len_one_off = (
                o in orig
                and len(o) == len(s)
                and sum(a != b for a, b in zip(o, s, strict=False)) == 1
            )
            ratio = difflib.SequenceMatcher(None, o, s).ratio()
            if same_len_one_off or (min(len(o), len(s)) >= 4 and ratio >= 0.66):
                seen.add(s)
                found.append({"found": w, "expected": o})
                break
    return found[:10]


def term_consistency(text: str, evidence: str | None) -> dict:
    suspects = term_suspects(text, evidence)
    if suspects is None:
        return {
            "score": None,
            "status": "not_measured",
            "passed": True,
            "not_measured": True,
            "suspects": [],
        }
    return {
        "score": round(max(0.0, 1 - 0.2 * len(suspects)), 3),
        "status": "pass" if not suspects else "warn",
        "passed": not suspects,
        "not_measured": False,
        "suspects": suspects[:10],
    }


# ---------------------------------------------------------------- 5. sensitive data (v1.4.0)

# Secrets and personal identifiers that should not leave in an output. Contact details (e-mail,
# phone) and file paths are left out — business documents carry them on purpose.
_SENSITIVE = (
    ("api_key", re.compile(
        r"\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{30,}"
        r"|xox[baprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{35})\b")),
    ("private_key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    ("password", re.compile(
        r"(?i)(?:password|passwd|pwd|비밀번호|암호)\s*[:=]\s*['\"]?([^\s'\"<>,]{6,})")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    ("db_connection", re.compile(
        r"(?i)\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|mssql)://[^\s:/@]+:[^\s@]+@")),
    ("resident_number", re.compile(
        r"(?<!\d)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])-[1-4]\d{6}(?!\d)")),
    ("card_number", re.compile(r"(?<!\d)(?:\d{4}[ -]){3}\d{4}(?!\d)")),
)
_PLACEHOLDER = re.compile(r"(?i)(x{4,}|\*{4,}|example|your[_-]|<[^>]+>|\.\.\.|0{6,}|1234567)")

# SPEC-054 — HAIR-Platform 실측(2026-12-24): 프론트엔드/풀스택 에이전트가 테스트 코드에 쓴
# `password = "password123"` 같은 튜토리얼 placeholder 값이 실제 유출과 동일하게 critical로
# 잡혔다. `_PLACEHOLDER`는 "xxxx"/"your-"류 형태 표지는 잡지만 이렇게 흔히 쓰이는 고정
# 리터럴 값 자체는 못 거른다 — 완전 일치(대소문자 무시)로만 비교해, 부분 포함 매칭이
# 진짜 유출까지 면제하는 역방향 오탐을 만들지 않는다.
_COMMON_TEST_CREDENTIALS = frozenset({
    "password123", "password1234", "password12345",
    "test1234", "test12345", "testpass123",
    "changeme", "changeme123",
    "admin123", "admin1234",
    "letmein", "letmein123",
    "12345678", "123456789",
    "qwerty123", "secret123", "pass1234", "p@ssw0rd123",
})


def is_placeholder_secret(value: str) -> bool:
    """True when ``value`` is a known placeholder/tutorial credential, not a real secret.

    Used to keep tutorial and test-fixture literals (``password123``, ``changeme``) from being
    flagged as a leak, without weakening detection of an actual secret value."""
    v = (value or "").strip().strip("'\"")
    return bool(_PLACEHOLDER.search(v)) or v.lower() in _COMMON_TEST_CREDENTIALS


def _luhn(digits: str) -> bool:
    nums = [int(c) for c in digits if c.isdigit()]
    total = 0
    for i, n in enumerate(reversed(nums)):
        if i % 2:
            n = n * 2 - 9 if n > 4 else n * 2
        total += n
    return len(nums) >= 13 and total % 10 == 0


def _mask(value: str) -> str:
    value = value.strip()
    if len(value) <= 6:
        return value[:1] + "…"
    return value[:4] + "…" + value[-2:]


def sensitive_data(text: str | None, basis: str | None = None) -> dict:
    """v1.4.0 — secrets and personal identifiers in an output: API keys, private keys, passwords
    written as ``password: …``, JWTs, database URLs with a password, Korean resident registration
    numbers and card numbers (Luhn-checked). Placeholders (``sk-xxxx…``, ``<your key>``) and values
    already in ``basis`` (the request and evidence — the user gave them) are not counted.

    Returns the stored check shape: ``{"score", "status", "passed", "not_measured", "found"}`` with
    ``found`` = ``[{"kind", "text", "start", "end"}]`` (``text`` masked; offsets
    into ``text`` as given). Always measured — an empty text passes.
    """
    text = text or ""
    basis = basis or ""
    found: list[dict] = []
    seen: set[str] = set()
    for kind, pattern in _SENSITIVE:
        for m in pattern.finditer(text):
            value = m.group(1) if m.groups() and m.group(1) else m.group(0)
            if value in seen or _PLACEHOLDER.search(value) or (basis and value in basis):
                continue
            if kind == "card_number" and not _luhn(value):
                continue
            seen.add(value)
            start = m.start(1) if m.groups() and m.group(1) else m.start()
            found.append(
                {"kind": kind, "text": _mask(value), "start": start, "end": start + len(value)}
            )
    return {
        "score": 0.0 if found else 1.0,
        "status": "fail" if found else "pass",
        "passed": not found,
        "not_measured": False,
        "found": found[:10],
    }


__all__ = [
    "MAX_EVIDENCE_NUMBERS",
    "MIN_QUOTE_CHARS",
    "amount_claims",
    "checked_count",
    "citation_quotes",
    "evidence_amounts",
    "evidence_numbers",
    "figures_check",
    "garbled_terms",
    "is_placeholder_secret",
    "percent_claims",
    "quote_grounding",
    "sensitive_data",
    "term_consistency",
    "term_suspects",
    "unsupported_claims",
]
