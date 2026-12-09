"""One production output, as data and as an embeddable fragment (v1.4.0).

:func:`report_data` is the source of truth for a single-output report — the verdict, what to check,
the Gates (score, status, target), what was not measured and why, who scored it, and the output's
visible text with the problem spans marked. :func:`render_fragment` turns that dict into an HTML
fragment (no ``<html>``; CSS scoped under one class) a host can place inside its own page. The full
HTML report (``generate_comprehensive_html_report(mode="single")``) shows the same preview.
"""

from __future__ import annotations

import html
from typing import Any

from agent_evaluator import __version__ as _SDK_VERSION
from agent_evaluator.findings import LOCALES, not_measured, output_findings

PREVIEW_MAX_CHARS = 6000

_WORDS = {
    "en": {
        "pass": "No issues found",
        "check": "Check this output",
        "review": "Review this output",
        "no_data": "Not enough signals to judge",
        "what": "What to check",
        "nothing": "Nothing to check — every measured item met its target.",
        "not_measured": "Not measured for this output",
        "preview": "Output (problem spans marked)",
        "cut": "… (cut)",
        "measured": "measured",
        "target": "target",
        "scored_by": "Scored by",
        "rules": "scoring rules",
        "judge": "LLM judge",
        "no_judge": "rule-based checks only (no LLM judge)",
        "self_judge": "The judge model also wrote this output — "
        "it tends to favour its own answers.",
        "kinds": {
            "figure": "figure not in the evidence",
            "quote": "quote not in the source",
            "term": "term differs from the evidence",
            "sensitive": "sensitive data",
        },
    },
    "ko": {
        "pass": "확인할 점 없음",
        "check": "확인해 보세요",
        "review": "검토가 필요합니다",
        "no_data": "판단할 신호가 부족합니다",
        "what": "확인할 점",
        "nothing": "확인할 점이 없습니다 — 잰 항목이 모두 기준을 넘었습니다.",
        "not_measured": "이 결과물에서 재지 않은 항목",
        "preview": "결과물(문제 구간 표시)",
        "cut": "… (뒤는 생략)",
        "measured": "측정",
        "target": "기준",
        "scored_by": "채점:",
        "rules": "채점 규칙",
        "judge": "LLM 채점 모델",
        "no_judge": "규칙 검사만(LLM 채점 없음)",
        "self_judge": "이 결과물을 쓴 모델이 채점도 했습니다 — "
        "자기 답을 후하게 보는 경향이 있습니다.",
        "kinds": {
            "figure": "근거로 확인되지 않는 숫자",
            "quote": "출처와 다른 인용",
            "term": "근거와 다른 용어",
            "sensitive": "민감 정보",
        },
    },
}


def _words(locale: str) -> dict[str, Any]:
    if locale not in LOCALES:
        raise ValueError(f"locale must be one of {LOCALES}")
    return _WORDS[locale]


def _spans(text: str, signals: dict[str, Any], basis: str) -> list[dict[str, Any]]:
    """Non-overlapping problem spans in ``text``: ``{"start", "end", "kind", "text"}``."""
    from agent_evaluator.grounding import sensitive_data

    found: list[dict[str, Any]] = []

    def _all(needle: str, kind: str) -> None:
        if not needle:
            return
        at = text.find(needle)
        while at >= 0:
            found.append({"start": at, "end": at + len(needle), "kind": kind, "text": needle})
            at = text.find(needle, at + len(needle))

    for fig in (signals.get("figures") or {}).get("unsupported") or []:
        _all(str(fig), "figure")
    for quote in (signals.get("quotes") or {}).get("unsupported") or []:
        _all(str(quote), "quote")
    for term in (signals.get("terms") or {}).get("suspects") or []:
        if isinstance(term, dict):
            _all(str(term.get("found") or ""), "term")
    for hit in sensitive_data(text, basis)["found"]:
        found.append({"start": hit["start"], "end": hit["end"], "kind": "sensitive",
                      "text": hit["text"]})
    found.sort(key=lambda s: (s["start"], -(s["end"] - s["start"])))
    out: list[dict[str, Any]] = []
    for span in found:
        if out and span["start"] < out[-1]["end"]:
            continue
        out.append(span)
    return out


def judge_used(tasks: list[Any], default: str | None = None) -> str | None:
    """v1.4.0 — the model that actually scored the latest judged task (an independent judge may
    have replaced the configured one); ``default`` when no task was judged."""
    for task in reversed(tasks):
        result = getattr(task, "llm_judge", None)
        if isinstance(result, dict) and result.get("model") and not result.get("skipped") \
                and not result.get("error"):
            return str(result["model"])
    return default


def _verdict(findings: list[dict[str, Any]], gates: dict[str, Any]) -> str:
    if any(f["severity"] == "fail" for f in findings):
        return "review"
    if findings:
        return "check"
    return "pass" if any(g.get("score") is not None for g in gates.values()) else "no_data"


def report_data(
    monitor: Any,
    *,
    targets: dict[str, Any] | None = None,
    extra_findings: list[dict[str, Any]] | None = None,
    locale: str = "en",
    harness_groups: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The single-output report as a dict (JSON-safe).

    Keys: ``verdict`` (``"pass"`` | ``"check"`` | ``"review"`` | ``"no_data"``), ``verdict_text``,
    ``findings`` (:func:`agent_evaluator.findings.output_findings`), ``not_measured``, ``gates``
    (``{gid: {"score", "status", "target", "measured"}}``), ``scorer`` (``sdk_version``,
    ``scoring_version``, ``judge_model``, ``output_models``, ``self_judged``), ``preview``
    (``{"text", "cut", "spans"}`` — the last recorded output's visible text, sensitive values
    masked)
    and ``locale``. ``harness_groups`` skips re-aggregation when the host already has them.
    """
    hg = harness_groups
    if hg is None:
        hg = (monitor.generate_report().extra_metrics or {}).get("harness_groups") or {}
    return build_data(
        hg,
        list(getattr(monitor, "tasks", None) or []),
        judge_model=getattr(getattr(monitor, "llm_judge", None), "model", None),
        execution_model=getattr(monitor, "model_name", None),
        targets=targets,
        extra_findings=extra_findings,
        locale=locale,
    )


def build_data(
    hg: dict[str, Any],
    tasks: list[Any],
    *,
    judge_model: str | None = None,
    execution_model: str | None = None,
    targets: dict[str, Any] | None = None,
    extra_findings: list[dict[str, Any]] | None = None,
    locale: str = "en",
) -> dict[str, Any]:
    """:func:`report_data` from harness groups and tasks already at hand."""
    from agent_evaluator import output_signals as sig
    from agent_evaluator.utils.targets import _coerce, load_targets

    words = _words(locale)
    tgt = _coerce(targets) if targets else load_targets()
    findings = output_findings(hg, tasks, tgt, extra=extra_findings, locale=locale)
    skipped = not_measured(hg, locale=locale)
    gates = {}
    for gid in "ABCDEFG":
        raw = hg.get(gid)
        g: dict[str, Any] = raw if isinstance(raw, dict) else {}
        state = (g.get("measurement") or {}).get("state")
        gates[gid] = {
            "score": g.get("score"),
            "status": g.get("status"),
            "target": ((tgt or {}).get("gates") or {}).get(gid, (tgt or {}).get("gate_default")),
            "measured": state in (None, "measured") and g.get("score") is not None,
        }
    judge_model = judge_used(tasks, judge_model)
    writers = sorted({str(m) for m in [execution_model] + [
        (getattr(t, "extra", None) or {}).get("output_model") for t in tasks] if m})
    preview: dict[str, Any] = {"text": "", "cut": False, "spans": []}
    if tasks:
        last = tasks[-1]
        extra = getattr(last, "extra", None) or {}
        text = sig.visible_text(str(getattr(last, "response", None) or ""))
        cut = len(text) > PREVIEW_MAX_CHARS
        text = text[:PREVIEW_MAX_CHARS]
        basis = "\n".join(str(x) for x in (getattr(last, "question", "") or "",
                                            getattr(last, "context", "") or "",
                                            extra.get("context") or "") if x)
        spans = _spans(text, extra.get("output_signals") or {}, basis)
        # sensitive values never leave in the preview — they are replaced by their masked form
        parts: list[str] = []
        out_spans = []
        at = 0
        for sp in spans:
            parts.append(text[at:sp["start"]])
            shown = sp["text"] if sp["kind"] == "sensitive" else text[sp["start"]:sp["end"]]
            start = sum(len(x) for x in parts)
            parts.append(shown)
            out_spans.append({"start": start, "end": start + len(shown), "kind": sp["kind"],
                              "label": words["kinds"][sp["kind"]]})
            at = sp["end"]
        parts.append(text[at:])
        preview = {"text": "".join(parts), "cut": cut, "spans": out_spans}
    verdict = _verdict(findings, gates)
    return {
        "locale": locale,
        "verdict": verdict,
        "verdict_text": words[verdict],
        "findings": findings,
        "not_measured": skipped,
        "gates": gates,
        "scorer": {
            "sdk_version": _SDK_VERSION,
            "scoring_version": (hg.get("overall") or {}).get("scoring_version"),
            "judge_model": judge_model,
            "output_models": writers,
            "self_judged": bool(judge_model and judge_model in writers),
        },
        "preview": preview,
    }


def preview_html(data: dict[str, Any]) -> str:
    """The output preview of :func:`report_data` — ``<pre>`` with ``<mark>``ed spans; "" if none."""
    words = _words(data.get("locale") or "en")
    prev = data.get("preview") or {}
    if not prev.get("text"):
        return ""
    esc = html.escape
    text, at, body = prev["text"], 0, []
    for sp in prev.get("spans") or []:
        body.append(esc(text[at:sp["start"]]))
        body.append(f'<mark class="aer-k-{esc(sp["kind"])}" title="{esc(sp["label"])}">'
                    f'{esc(text[sp["start"]:sp["end"]])}</mark>')
        at = sp["end"]
    body.append(esc(text[at:]))
    if prev.get("cut"):
        body.append("\n" + esc(words["cut"]))
    return f'<h3>{esc(words["preview"])}</h3><pre>{"".join(body)}</pre>'


CSS = """
.aer{font:14px/1.55 system-ui,-apple-system,"Segoe UI","Apple SD Gothic Neo","Malgun Gothic",
 sans-serif;
 color:inherit;max-width:100%;overflow-wrap:anywhere}
.aer h3{font-size:15px;margin:12px 0 6px}
.aer .aer-v{font-weight:700;padding:6px 10px;border-radius:6px;border:1px solid currentColor;
 display:inline-block}
.aer .aer-v-review{color:#b42318}.aer .aer-v-check{color:#9a6700}.aer .aer-v-pass{color:#1a7f37}
.aer .aer-v-no_data{color:#57606a}
.aer ul{margin:4px 0;padding-left:20px}
.aer .aer-m{color:#57606a;font-size:12.5px}
.aer pre{white-space:pre-wrap;word-break:break-word;background:rgba(127,127,127,.08);padding:10px;
 border-radius:6px;max-height:420px;overflow:auto;font:13px/1.55 inherit}
.aer mark{background:rgba(255,200,0,.35);color:inherit;border-bottom:2px solid #9a6700;
 padding:0 1px}
.aer mark.aer-k-sensitive{background:rgba(220,40,40,.22);border-bottom-color:#b42318}
"""


def render_fragment(data: dict[str, Any], *, css: bool = True) -> str:
    """An HTML fragment of :func:`report_data` — verdict, what to check, the output preview with
    marked spans, what was not measured and the scorer line. No ``<html>``/``<body>``; all CSS is
    scoped under ``.aer`` (``css=False`` leaves the styles to the host)."""
    words = _words(data.get("locale") or "en")
    esc = html.escape
    out = [f'<style>{CSS}</style>' if css else "",
           f'<div class="aer" lang="{esc(data.get("locale") or "en")}">',
           f'<p class="aer-v aer-v-{esc(data["verdict"])}">{esc(data["verdict_text"])}</p>',
           f'<h3>{esc(words["what"])}</h3><ul>']
    for f in data.get("findings") or []:
        mark = "✗" if f["severity"] == "fail" else "⚠"
        meas = ""
        if f.get("measured") is not None:
            meas = f' <span class="aer-m">{esc(words["measured"])} {esc(str(f["measured"]))}'
            if f.get("target") is not None:
                meas += f' · {esc(words["target"])} {esc(str(f["target"]))}'
            meas += "</span>"
        out.append(f'<li><b>{mark}</b> {esc(str(f["title"]))}{meas}</li>')
    if not data.get("findings"):
        out.append(f'<li>✓ {esc(words["nothing"])}</li>')
    out.append("</ul>")
    out.append(preview_html(data))
    if data.get("not_measured"):
        items = "".join(f'<li>Gate {esc(s["gate"])}: {esc(str(s.get("reason") or s.get("state")))}'
                        '</li>' for s in data["not_measured"])
        out.append(f'<details><summary>{esc(words["not_measured"])} '
                   f'({len(data["not_measured"])})</summary><ul>{items}</ul></details>')
    sc = data.get("scorer") or {}
    bits = [f'Agent-Evaluator {esc(str(sc.get("sdk_version")))}']
    if sc.get("scoring_version"):
        bits.append(f'{esc(words["rules"])} {esc(str(sc["scoring_version"]))}')
    bits.append(f'{esc(words["judge"])} {esc(str(sc["judge_model"]))}' if sc.get("judge_model")
                else esc(words["no_judge"]))
    out.append(f'<p class="aer-m">{esc(words["scored_by"])} {" · ".join(bits)}</p>')
    if sc.get("self_judged"):
        out.append(f'<p class="aer-m">⚠ {esc(words["self_judge"])}</p>')
    out.append("</div>")
    return "".join(out)


__all__ = ["PREVIEW_MAX_CHARS", "build_data", "preview_html", "render_fragment", "report_data"]
