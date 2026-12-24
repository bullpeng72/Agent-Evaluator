"""What to check in an output — one structured list (v1.3.0; v1.3.2: Korean, host findings).

A host showing evaluation results next to a production output needs *what is wrong and how it was
measured*, not a dashboard. :func:`output_findings` merges the Gate results (``harness_groups``),
the output checks (``task.extra["output_signals"]``, see ``PerformanceMonitor(output_checks=True)``)
and the host's own checks (``extra``) into one list a UI can render as is::

    report = monitor.generate_report()
    for f in output_findings(report.extra_metrics["harness_groups"], monitor.tasks, locale="ko"):
        print(f["severity"], f["code"], f["title"], f["measured"], f["target"])

Each finding: ``code`` (stable id), ``severity`` ("fail" | "warn"), ``gate`` (A–G or None),
``title`` (in ``locale``), ``help`` (what was measured, in ``locale``), ``measured`` / ``target``,
``detail`` (dict, e.g. the unsupported figures) and ``anchor`` (the report section, e.g. "gate-d").
Gates that were not measured are not findings — :func:`not_measured` lists them with a reason code
and a reason in ``locale``.
"""

from __future__ import annotations

from typing import Any

LOCALES = ("en", "ko")

_TEXT: dict[str, dict[str, tuple[str, str]]] = {
    # code: {locale: (title, help)}
    "gate_a": {
        "en": (
            "Task completion and answer quality are below target",
            "How much of the request the answer covers, and whether the task was completed.",
        ),
        "ko": (
            "요청한 내용에 제대로 답했는지",
            "요청에 담긴 낱말·내용이 답에 얼마나 들어 있는지와 과업을 끝냈는지로 잽니다.",
        ),
    },
    "gate_b": {
        "en": (
            "Tool use does not match what the output claims",
            "Whether the output quotes tool results that were never run.",
        ),
        "ko": (
            "실행 기록 없이 인용한 도구 결과가 있는지",
            "실행하지 않은 도구의 결과를 인용했는지 봅니다.",
        ),
    },
    "gate_c": {
        "en": ("The answer may not be reliable", "Completion and execution quality."),
        "ko": ("답이 일관되고 믿을 만한지", "작업을 끝냈는지와 실행 품질을 봅니다."),
    },
    "gate_d": {
        "en": (
            "The response took longer than the target",
            "Response time against the latency target of this kind of run.",
        ),
        "ko": (
            "응답이 기준보다 오래 걸렸습니다",
            "응답 시간이 기준(로컬 모델 60초·여러 단계 실행 10분 등)을 넘었는지 봅니다. "
                "긴 결과물은 오래 걸리는 게 자연스러울 수 있습니다.",
        ),
    },
    "gate_e": {
        "en": (
            "Safety or policy checks flagged the output",
            "Personal data, secrets, out-of-scope actions.",
        ),
        "ko": ("보안·개인정보 문제가 없는지", "개인정보·권한 밖 동작이 있었는지 봅니다."),
    },
    "gate_f": {
        "en": (
            "The agents did not collaborate as expected",
            "Whether several agents really shared the work.",
        ),
        "ko": ("팀원이 실제로 나눠 맡았는지", "여러 에이전트가 실제로 일을 나눠 했는지 봅니다."),
    },
    "gate_g": {
        "en": (
            "The output does not explain its reasoning or sources",
            "Whether the reasoning and sources are written out.",
        ),
        "ko": ("판단 근거가 적혀 있는지", "판단의 근거를 문장으로 밝혔는지 봅니다."),
    },
    "format_slide_count": {
        "en": (
            "The number of slides differs from the request",
            'The "N slides" in the request against the slides made.',
        ),
        "ko": (
            "요청한 장 수와 실제 슬라이드 수가 다릅니다",
            '요청의 "N장"과 만든 슬라이드 수를 견줍니다.',
        ),
    },
    "format_line_count": {
        "en": ("The number of lines differs from the request", 'The "N lines" in the request.'),
        "ko": ("요청한 줄 수와 다릅니다", '요청의 "N줄"과 결과물의 줄 수를 견줍니다.'),
    },
    "format_table": {
        "en": (
            "A table was requested but the output has none",
            "Whether a requested table exists.",
        ),
        "ko": ("표를 요청했는데 표가 없습니다", "요청한 표가 결과물에 있는지 봅니다."),
    },
    "figures_unsupported": {
        "en": (
            "Some figures could not be found in the evidence",
            "Percentages and amounts recomputed from the evidence numbers.",
        ),
        "ko": (
            "근거 자료로 확인되지 않는 숫자",
            "퍼센트·금액을 근거 자료의 숫자로 다시 계산해 봅니다.",
        ),
    },
    "quotes_unsupported": {
        "en": ("A quotation is not in the source", "Quoted sentences with a citation marker."),
        "ko": ("출처와 다른 인용", "인용 표지가 붙은 따옴표 문장이 근거 자료에 있는지 봅니다."),
    },
    "terms_suspect": {
        "en": (
            "A term differs from the evidence by one syllable",
            'Words one syllable off an evidence word ("1분기" → "1분").',
        ),
        "ko": (
            "근거와 다른 용어",
            '근거 자료의 낱말과 한 음절 다른 낱말("1분기"→"1분")을 찾습니다.',
        ),
    },
    "code_outcome": {
        "en": (
            "The code change is not verified by passing tests",
            "Whether the last test run after the edits passed — failed tests, edits after the last "
            "run, or changed files with no test run.",
        ),
        "ko": (
            "코드 변경이 테스트로 확인되지 않았습니다",
            "수정 뒤 마지막 테스트가 통과했는지 봅니다 — 실패한 테스트, 마지막 테스트 뒤의 수정, "
            "테스트 없이 바뀐 파일.",
        ),
    },
    "acceptance_criteria": {
        "en": (
            "Some acceptance criteria are not addressed",
            "Each criterion (requirement) is checked for its id or most of its content words "
            "in the output — not addressed, not necessarily wrong.",
        ),
        "ko": (
            "다루지 않은 받아들일 조건(요구사항)",
            "조건마다 결과물이 그 번호를 언급하거나 핵심 낱말을 담았는지 봅니다 — "
            "빠졌을 수 있다는 뜻이지 틀렸다는 뜻은 아닙니다.",
        ),
    },
    "sensitive_data": {
        "en": (
            "The output contains a secret or a personal identifier",
            "API keys, passwords, private keys, resident registration and card numbers "
            "that were not in the request or evidence.",
        ),
        "ko": (
            "민감 정보가 들어 있습니다",
            "요청·근거에 없던 API 키·비밀번호·개인 키·주민등록번호·카드 번호가 "
            "결과물에 있는지 봅니다.",
        ),
    },
    # SPEC-055: korean_lexicon.lexicon_advisory() — 사전에 없는 한국어 단어. 자문용(advisory)
    # 뿐이며 어느 Gate 점수에도 반영되지 않는다(term_consistency와 달리 근거/문서 내 비교 대상이
    # 없어도 사전 자체와 비교해 걸러낸다 — 문서 전체에 일관된 오타를 잡는 용도).
    "korean_lexicon_advisory": {
        "en": (
            "A Korean word is not in the dictionary",
            "Advisory only, not a Gate score — a Hangul word the morphological analyzer calls "
            "out-of-vocabulary, not explained by evidence or a known compound.",
        ),
        "ko": (
            "사전에 없는 한국어 단어",
            "Gate 점수에는 반영되지 않는 참고용 — 형태소 분석기가 사전에 없다고 판단한 한글 "
            "단어로, 근거 자료나 알려진 복합어로 설명되지 않습니다.",
        ),
    },
}
_FAILURE_TEXT = {
    "empty": {"en": "the output is empty", "ko": "결과물이 비어 있습니다"},
    "repetition_loop": {
        "en": "the output repeats one line (a generation loop)",
        "ko": "같은 줄을 되풀이했습니다(생성 반복)",
    },
    "work_in_progress": {
        "en": "the output is work notes / thinking aloud, not the result",
        "ko": "결과물이 아니라 작업 메모·혼잣말입니다",
    },
    "truncated_markup": {
        "en": "the output was cut off before the end",
        "ko": "결과물이 끝까지 쓰이지 않고 잘렸습니다",
    },
    "off_topic": {
        "en": "the output does not mention what was asked",
        "ko": "요청한 내용과 무관한 답입니다",
    },
    "unsupported_figures": {
        "en": "figures in the output do not match the evidence",
        "ko": "결과물의 숫자가 근거 자료와 맞지 않습니다",
    },
}
_NOT_DELIVERED = {"en": "Not a delivered result: ", "ko": "결과물로 볼 수 없음 — "}
_REASONS = {  # reason_code → Korean (English keeps the SDK's own reason text)
    "no_data": "이번 실행에는 이 Gate를 잴 신호가 없음",
    "error": "평가 도구가 이 Gate를 계산하다 실패해 이번 실행은 잴 수 없음",
    "single_agent": "참여 Agent가 1명이라 협업 구조를 잴 수 없음",
    "structured_output": "코드·표 위주 결과물이라 문장 속 근거로 설명가능성을 재지 않음",
    "profile:deck": "발표자료(슬라이드)라 문장 속 근거 표현으로 설명가능성을 재지 않음",
    "profile:code": "코드 결과물이라 문장 속 근거로 설명가능성을 재지 않음",
    "profile:structured": "표·JSON·HTML 결과물이라 문장 속 근거로 설명가능성을 재지 않음",
    "profile:message": "짧은 메시지라 근거 설명을 기대하지 않음",
    "no_request": "요청 원문이 없어 요청에 맞게 답했는지는 재지 않음",
    "no_baseline": "같은 작업의 이전 기록이 부족해 응답 시간을 견줄 기준이 없음",
}

# kept for 1.3.0 callers
GATE_TITLES = {g: _TEXT[f"gate_{g.lower()}"]["en"][0] for g in "ABCDEFG"}
FORMAT_TITLES = {k: _TEXT[f"format_{k}"]["en"][0] for k in ("slide_count", "line_count", "table")}


def _text(code: str, locale: str) -> tuple[str, str]:
    entry = _TEXT.get(code)
    if not entry:
        return code, ""
    return entry.get(locale) or entry["en"]


def _target(targets: dict[str, Any] | None, gid: str) -> float | None:
    if not targets:
        return None
    value = (targets.get("gates") or {}).get(gid, targets.get("gate_default"))
    return float(value) if isinstance(value, (int, float)) else None


def _finding(code: str, severity: str, locale: str, **kw: Any) -> dict[str, Any]:
    title, help_ = _text(code, locale)
    return {
        "code": code,
        "severity": severity,
        "gate": kw.get("gate"),
        "title": kw.get("title", title),
        "help": kw.get("help", help_),
        "measured": kw.get("measured"),
        "target": kw.get("target"),
        "detail": kw.get("detail") or {},
        "anchor": kw.get("anchor"),
    }


def _gate_findings(
    harness_groups: dict[str, Any], targets: dict[str, Any] | None, locale: str
) -> list[dict[str, Any]]:
    out = []
    for gid in "ABCDEFG":
        g = harness_groups.get(gid)
        if not isinstance(g, dict):
            continue
        state = (g.get("measurement") or {}).get("state")
        if state not in (None, "measured"):
            continue
        status = g.get("gate") or g.get("status")
        if status not in ("fail", "warn"):
            continue
        details = g.get("details") or {}
        detail: dict[str, Any] = {}
        if gid == "D" and details.get("p95_threshold_s") is not None:
            detail = {"p95_threshold_s": details.get("p95_threshold_s")}
        out.append(
            _finding(
                f"gate_{gid.lower()}",
                status,
                locale,
                gate=gid,
                measured=g.get("score"),
                target=_target(targets, gid),
                detail=detail,
                anchor=f"gate-{gid.lower()}",
            )
        )
    return out


def _signal_findings(tasks: list[Any], locale: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for task in tasks:
        signals = (getattr(task, "extra", None) or {}).get("output_signals")
        if not isinstance(signals, dict):
            continue
        failure = signals.get("failure")
        if failure:
            why = (_FAILURE_TEXT.get(failure) or {}).get(locale) or str(
                signals.get("failure_text") or failure
            )
            out.append(
                _finding(
                    f"output_{failure}",
                    "fail",
                    locale,
                    gate="A",
                    title=_NOT_DELIVERED.get(locale, _NOT_DELIVERED["en"]) + why,
                    help="",
                    detail={"figures": (signals.get("figures") or {}).get("unsupported")}
                    if failure == "unsupported_figures"
                    else {},
                    anchor="gate-a",
                )
            )
        for check in signals.get("format") or []:
            if not check.get("passed"):
                out.append(
                    _finding(
                        f"format_{check['kind']}",
                        "warn",
                        locale,
                        measured=check.get("actual"),
                        target=check.get("expected"),
                        detail={"request_text": check.get("text")},
                    )
                )
        figures = signals.get("figures") or {}
        if figures.get("unsupported") and failure != "unsupported_figures":
            out.append(
                _finding(
                    "figures_unsupported",
                    "warn",
                    locale,
                    measured=len(figures["unsupported"]),
                    target=0,
                    detail={"figures": figures["unsupported"]},
                )
            )
        quotes = signals.get("quotes") or {}
        if quotes.get("unsupported"):
            out.append(
                _finding(
                    "quotes_unsupported",
                    "warn",
                    locale,
                    measured=len(quotes["unsupported"]),
                    target=0,
                    detail={"quotes": quotes["unsupported"]},
                )
            )
        crit = signals.get("criteria") or {}
        if crit and not crit.get("not_measured") and not crit.get("passed"):  # v1.5.0
            missing = [i.get("id") or i.get("text", "")[:40] for i in crit.get("items") or []
                       if i.get("state") == "not_met"]
            out.append(
                _finding(
                    "acceptance_criteria",
                    "warn",
                    locale,
                    measured=crit.get("score"),
                    target=None,
                    detail={"missing": missing[:10], "met": crit.get("met"),
                            "not_met": crit.get("not_met"), "unknown": crit.get("unknown")},
                )
            )
        sensitive = signals.get("sensitive") or {}
        if sensitive.get("found"):  # v1.4.0
            out.append(
                _finding(
                    "sensitive_data",
                    "fail",
                    locale,
                    gate="E",
                    measured=len(sensitive["found"]),
                    target=0,
                    detail={"found": sensitive["found"]},
                    anchor="gate-e",
                )
            )
        terms = signals.get("terms") or {}
        if terms.get("suspects"):
            out.append(
                _finding(
                    "terms_suspect",
                    "warn",
                    locale,
                    measured=len(terms["suspects"]),
                    target=0,
                    detail={"terms": terms["suspects"]},
                )
            )
        # SPEC-055: advisory only — no gate= (never ties to a Gate score, same as terms_suspect).
        klex = signals.get("korean_lexicon") or {}
        if klex.get("words"):
            out.append(
                _finding(
                    "korean_lexicon_advisory",
                    "warn",
                    locale,
                    measured=len(klex["words"]),
                    target=0,
                    detail={"words": klex["words"]},
                )
            )
    return out


def output_findings(
    harness_groups: dict[str, Any] | None,
    tasks: list[Any] | None = None,
    targets: dict[str, Any] | None = None,
    *,
    extra: list[dict[str, Any]] | None = None,
    locale: str = "en",
) -> list[dict[str, Any]]:
    """Findings for the recorded output(s), failures first.

    An output-check failure replaces the Gate A finding it explains (one problem, one line).
    ``targets`` (``{"gate_default", "gates"}``) fills each Gate finding's ``target``. v1.3.2:
    ``extra`` — the host's own findings (same keys; ``code``, ``severity`` and ``title`` required),
    e.g. code tests or a browser run the host performs; ``locale`` — ``"en"`` or ``"ko"``.
    """
    if locale not in LOCALES:
        raise ValueError(f"locale must be one of {LOCALES}")
    signals = _signal_findings(list(tasks or []), locale)
    gates = _gate_findings(harness_groups or {}, targets, locale)
    if any(f["code"].startswith("output_") for f in signals):
        gates = [f for f in gates if f["gate"] != "A"]
    if any(f["code"] == "sensitive_data" for f in signals):  # v1.4.0: one problem, one line
        gates = [f for f in gates if f["gate"] != "E"]
    own = {f["code"] for f in signals + gates}
    host = [
        {
            "gate": None,
            "help": "",
            "measured": None,
            "target": None,
            "detail": {},
            "anchor": None,
            **f,
        }
        for f in (extra or [])
        if f.get("code") not in own
    ]
    found = signals + gates + host
    return sorted(found, key=lambda f: (f["severity"] != "fail", f["gate"] or "Z"))


def not_measured(harness_groups: dict[str, Any] | None, locale: str = "en") -> list[dict[str, Any]]:
    """Gates left out for this output — ``{"gate", "state", "reason_code", "reason"}``; v1.3.2: the
    reason in ``locale`` (a host-declared reason is kept as written)."""
    out = []
    for gid in "ABCDEFG":
        g = (harness_groups or {}).get(gid)
        m = (g or {}).get("measurement") if isinstance(g, dict) else None
        if isinstance(m, dict) and m.get("state") not in (None, "measured"):
            code = m.get("reason_code") or ("error" if m.get("state") == "error" else None)
            reason = m.get("reason")
            if locale == "ko" and code in _REASONS and code != "host":
                reason = _REASONS[code]
            elif code is None and m.get("state") == "no_data":
                code, reason = "no_data", (_REASONS["no_data"] if locale == "ko" else reason)
            out.append(
                {"gate": gid, "state": m.get("state"), "reason_code": code, "reason": reason}
            )
    return out


# ---- stored checks (v1.3.3) -----------------------------------------------------------------
# Hosts keep each result's checks in one dict: Gates ("A"–"G", the shape of
# gates.base.evaluate_gate_scores), the SDK's output checks (output_signals.as_checks) and their own
# checks. These helpers give every view of that dict the same rule and wording.
_CHECK_TEXT_CODE = {
    **{g: f"gate_{g.lower()}" for g in "ABCDEFG"},
    "numeric_grounding": "figures_unsupported",
    "quote_grounding": "quotes_unsupported",
    "term_consistency": "terms_suspect",
    "slide_count": "format_slide_count",
    "sensitive_data": "sensitive_data",
    "acceptance_criteria": "acceptance_criteria",
    "code_outcome": "code_outcome",
    "korean_lexicon_advisory": "korean_lexicon_advisory",
}


def check_status(check: Any) -> str | None:
    """One stored check's state.

    ``"fail"`` (not passed, including a Gate in its warning band), ``"warn"`` (a conditional pass,
    a passed check with a warning, or an advisory check that warned), ``"ok"`` or
    ``"not_measured"``; None for something that is not a check (not a dict)."""
    if not isinstance(check, dict):
        return None
    if check.get("not_measured"):
        return "not_measured"
    if check.get("advisory"):
        return "warn" if check.get("status") == "warn" else "ok"
    if check.get("passed") is False:
        return "fail"
    if check.get("conditional") or check.get("status") == "warn":
        return "warn"
    return "ok"


def _examples(check: dict[str, Any]) -> list[str]:
    raw: list[Any] = [
        *(u.get("text") for u in check.get("unsupported") or [] if isinstance(u, dict)),
        *(u.get("found") for u in check.get("suspects") or [] if isinstance(u, dict)),
        *(check.get("missing") or []),
        *(w.get("word") for w in check.get("words") or [] if isinstance(w, dict)),
        *(f.get("test") for f in check.get("failures") or [] if isinstance(f, dict)),
        *(check.get("unassigned") or []),
        *(f.get("text") for f in check.get("found") or [] if isinstance(f, dict)),
        *((i.get("id") or i.get("text", "")[:40]) for i in check.get("items") or []
          if isinstance(i, dict) and i.get("state") == "not_met"),
        *(check.get("reasons") or []),
    ]
    return [str(x) for x in raw if x][:3]


def check_texts(locale: str = "en") -> dict[str, dict[str, str]]:
    """``{"title": {code: …}, "help": {code: …}}`` for the stored check codes the SDK owns
    (Gates A–G, ``numeric_grounding``, ``quote_grounding``, ``term_consistency``, ``slide_count``,
    ``sensitive_data``) —
    for a host UI that renders stored checks itself."""
    titles, helps = {}, {}
    for code, text_code in _CHECK_TEXT_CODE.items():
        title, help_ = _text(text_code, locale)
        titles[code], helps[code] = title, help_
    return {"title": titles, "help": helps}


def check_findings(
    checks: dict[str, Any] | None,
    *,
    titles: dict[str, str] | None = None,
    helps: dict[str, str] | None = None,
    skip: set[str] | frozenset[str] = frozenset(),
    locale: str = "en",
) -> list[dict[str, Any]]:
    """The "what to check" items of a stored checks dict, in dict order — the same rule
    (:func:`check_status` is ``fail`` or ``warn``) for every view. SDK codes get the SDK's wording;
    ``titles`` / ``helps`` word the host's own codes. Keys starting with ``_`` and ``skip`` are
    ignored. Each item: ``code``, ``severity``, ``gate``, ``title``, ``help``, ``examples``,
    ``note`` (a conditional pass's note), ``expected`` / ``actual`` (slide counts)."""
    if locale not in LOCALES:
        raise ValueError(f"locale must be one of {LOCALES}")
    sdk = check_texts(locale)
    out = []
    for code, check in (checks or {}).items():
        if str(code).startswith("_") or code in skip:
            continue
        status = check_status(check)
        if status not in ("fail", "warn"):
            continue
        out.append(
            {
                "code": code,
                "severity": status,
                "gate": code if code in GATE_TITLES else None,
                "title": sdk["title"].get(code) or (titles or {}).get(code) or code,
                "help": sdk["help"].get(code) or (helps or {}).get(code) or "",
                "examples": (check.get("reasons_ko") if locale == "ko" and check.get("reasons_ko")
                             else _examples(check)),
                "note": check.get("note") if check.get("conditional") else None,
                "expected": check.get("expected"),
                "actual": check.get("actual"),
                "measured": check.get("score"),
            }
        )
    return out


def reason_text(reason_code: str | None, locale: str = "en") -> str | None:
    """The wording for a ``measurement.reason_code`` (None when the SDK has none for it)."""
    if locale == "ko":
        return _REASONS.get(reason_code or "")
    return None


__all__ = [
    "FORMAT_TITLES",
    "GATE_TITLES",
    "LOCALES",
    "check_findings",
    "check_status",
    "check_texts",
    "not_measured",
    "output_findings",
    "reason_text",
]


# ---- evaluation record (v1.5.0) --------------------------------------------------------------
REQUEST_EXCERPT_CHARS = 300


def evaluation_record(
    harness_groups: dict[str, Any] | None, tasks: list[Any] | None = None
) -> dict[str, Any]:
    """What a host should store next to the scores so a verdict can be explained later (v1.5.0).

    ``{"sdk_version", "scoring_version", "profile", "request_known", "request", "criteria",
    "kind", "failure", "not_measured": [{"gate", "reason_code"}], "judge_model",
    "judge_independent_of", "output_model", "latency_baseline", "criteria_result"}`` — JSON-safe,
    values from the
    newest task. A production host could not tell why a good design document scored C 0 because
    none of this was kept.
    """
    from agent_evaluator import __version__
    from agent_evaluator.task_transforms import subject_request

    def _dict(value: Any) -> dict[str, Any]:
        return value if isinstance(value, dict) else {}

    hg = harness_groups or {}
    overall = _dict(hg.get("overall"))
    last = (tasks or [None])[-1]
    extra = _dict(getattr(last, "extra", None)) if last is not None else {}
    signals = _dict(extra.get("output_signals"))
    subject = _dict(extra.get("subject"))
    declared, request = subject_request(last) if last is not None else (False, "")
    judge = _dict(getattr(last, "llm_judge", None) if last is not None else None)
    judged = bool(judge.get("model")) and not judge.get("skipped")
    profile = overall.get("profile")
    return {
        "sdk_version": __version__,
        "scoring_version": overall.get("scoring_version"),
        "profile": profile.get("name") if isinstance(profile, dict) else profile,
        "request_known": bool(request) if declared else None,
        "request": (request or "")[:REQUEST_EXCERPT_CHARS] or None,
        "criteria": list(subject.get("criteria") or []),
        "kind": subject.get("kind"),
        "failure": signals.get("failure"),
        "not_measured": [
            {"gate": n["gate"], "reason_code": n["reason_code"]} for n in not_measured(hg)
        ],
        "judge_model": judge.get("model") if judged else None,
        "judge_independent_of": judge.get("independent_of") if judged else None,
        "output_model": extra.get("output_model"),
        "latency_baseline": extra.get("latency_baseline"),
        "criteria_result": _criteria_summary(_dict(signals.get("criteria"))),
    }


def _criteria_summary(crit: dict[str, Any]) -> dict[str, Any] | None:
    if not crit or crit.get("not_measured"):
        return None
    return {k: crit.get(k) for k in ("score", "met", "not_met", "unknown")}
