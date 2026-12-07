"""v1.2 — precision and flexibility: language packs, graded Gate G, claimed-vs-actual tool use,
SLA classes, evaluation profiles and Gate-verdict calibration."""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

from agent_evaluator import PerformanceMonitor, create_taskresult
from agent_evaluator.gate_calibration import GateLabel, calibrate_gates
from agent_evaluator.gates.gate_b_behavioral.aggregate import tool_claims_of
from agent_evaluator.gates.gate_b_behavioral.evaluators import eval_tool_claims
from agent_evaluator.gates.gate_d_performance.configs import SLAConfig, register_sla_class
from agent_evaluator.gates.gate_d_performance.evaluators import eval_sla
from agent_evaluator.gates.gate_g_observability.aggregate import explainability_value
from agent_evaluator.gates.gate_g_observability.configs import ExplainabilityConfig
from agent_evaluator.gates.gate_g_observability.evaluators import eval_explainability, prose_of
from agent_evaluator.language_packs import (
    LanguagePack,
    detect_languages,
    get_language_pack,
    marker_pattern,
    register_language_pack,
)
from agent_evaluator.profiles import (
    EvalProfile,
    detect_profile,
    detect_task_kind,
    get_profile,
    register_profile,
)


def _task(tid="t", response="", **kw):
    kw.setdefault("question", "q")
    secs = kw.pop("execution_time_s", 1.0)
    import dataclasses

    t = create_taskresult(task_id=tid, response=response, **kw)
    return dataclasses.replace(t, execution_time=secs)


# ---------- language packs ----------

def test_language_detection_and_word_boundaries():
    assert detect_languages("매출은 because of price") == ["en", "ko"]
    assert detect_languages("plain english") == ["en"]
    pat = marker_pattern(["since", "근거"])
    assert not pat.search("a sincere reply") and pat.search("since then") and pat.search("근거는")


def test_register_language_pack_extends_non_answer_cues():
    from agent_evaluator.core.trackers.layer1 import is_non_answer

    text = "Bitte geben Sie die Quartalszahlen an, dann erstelle ich den Bericht."
    assert not is_non_answer(text)
    register_language_pack(LanguagePack(code="de-test", non_answer_cues=("bitte geben sie",)))
    try:
        assert is_non_answer(text)
        with pytest.raises(ValueError):
            register_language_pack(LanguagePack(code="de-test"))
    finally:
        from agent_evaluator import language_packs as lp
        lp._PACKS.pop("de-test", None)
    assert get_language_pack("ko").detect("한글")


# ---------- Gate G: prose only, graded, judge blend ----------

def test_one_marker_in_a_long_report_no_longer_earns_full_credit():
    cfg = ExplainabilityConfig()
    sentences = " ".join(f"Item {i} was reviewed and recorded in the ledger." for i in range(12))
    one = eval_explainability(sentences + " This matters because costs rose.", [], cfg)
    many = eval_explainability(" ".join(
        f"Item {i} rose because prices went up." for i in range(12)), [], cfg)
    assert 0 < one["score"] < 0.5 and many["score"] == 1.0
    legacy = eval_explainability(sentences + " This matters because costs rose.", [],
                                 ExplainabilityConfig(graded=False))
    assert legacy["score"] == 1.0  # v1.1 rule kept behind graded=False


def test_code_output_is_not_applicable_not_zero():
    code = "```python\n" + "\n".join(f"def f{i}(x):\n    return x * {i}" for i in range(20)) + "\n```"
    r = eval_explainability(code, [], ExplainabilityConfig())
    assert r["score"] is None and r["not_applicable"] and r["prose_ratio"] < 0.35
    assert prose_of("Revenue rose because prices went up.")[1] == 1.0


def test_korean_markers_come_from_the_language_pack():
    text = "3분기 매출이 12% 늘었다. 가격 인상 때문이다. 원가는 그대로였다. 따라서 이익률이 높아졌다."
    r = eval_explainability(text, [], ExplainabilityConfig(reasoning_markers=["because"]))
    assert r["has_reasoning"] and r["score"] == 1.0


def test_judge_explainability_blends_into_gate_g_value():
    t = _task(response="x", extra={"explainability": {"score": 0.4, "llm_blend_weight": 0.5}})
    assert explainability_value(t) == pytest.approx(0.4)
    t2 = _task(response="x", extra={"explainability": {"score": 0.4, "llm_blend_weight": 0.5}},
               llm_judge={"scores": {"explainability": 5}})
    assert explainability_value(t2) == pytest.approx(0.7)
    t3 = _task(response="x", llm_judge={"scores": {"explainability": 3}})
    assert explainability_value(t3) == pytest.approx(0.6)


def test_gate_g_is_not_applicable_when_every_output_is_code():
    m = PerformanceMonitor(output_dir=None)
    na = {"score": None, "not_applicable": True, "reason": "mostly code"}
    for i in range(3):
        m.record_task(_task(f"t{i}", "```py\nx=1\n```", extra={"explainability": na}))
    g = m._compute_harness_groups(m.tasks, {})["G"]
    assert g["measurement"]["state"] == "not_applicable"


# ---------- Gate B: claimed vs actual tool use ----------

TOOLS = {"style_check": ["style checker", "문체 점검기"]}


@pytest.mark.parametrize("response,calls,bad", [
    ("The style checker verdict: pass.", [], "uncalled"),
    ("문체 점검기 판정: 통과입니다.", [], "uncalled"),
    ("문체 점검기 판정: 통과입니다.", [{"name": "style_check"}], None),
    ("문체 점검기 판정: 통과입니다.", [{"name": "style_check", "error": "timeout"}], "failed"),
    ("제출 전에 문체 점검기로 확인하세요.", [], None),
    ("Run the style checker before you submit.", [], None),
])
def test_tool_claims(response, calls, bad):
    r = eval_tool_claims(response, calls, TOOLS)
    assert r is not None
    assert (r["claim_integrity"] == 0.0) == (bad is not None)
    if bad == "uncalled":
        assert r["uncalled_claims"] == ["style_check"]
    if bad == "failed":
        assert r["failed_claims"] == ["style_check"]


def test_tool_claims_are_opt_in_and_reach_gate_b():
    assert tool_claims_of(_task(response="The style checker verdict: pass.")) is None
    m = PerformanceMonitor(output_dir=None)
    m.record_task(_task("bad", "The style checker verdict: pass.",
                        extra={"available_tools": TOOLS}))
    m.record_task(_task("ok", "Totals are 1,200.", extra={"available_tools": TOOLS}))
    b = m._compute_harness_groups(m.tasks, {})["B"]
    assert b["details"]["avg_tool_claim_integrity"] == 0.5
    assert b["details"]["tool_claim_violations"][0]["task_id"] == "bad"
    assert b["score"] == 0.5


# ---------- SLA classes ----------

def test_sla_classes_set_targets_and_none_skips_latency():
    assert SLAConfig(sla_class="local_model").p95_ms == 60_000
    assert SLAConfig(sla_class="local_model", p95_ms=45_000).p95_ms == 45_000  # explicit wins
    slow = eval_sla(40.0, 100, None, SLAConfig(sla_class="local_model"))
    assert slow["sla_met"]
    assert not eval_sla(40.0, 100, None, SLAConfig())["sla_met"]
    off = eval_sla(9999.0, 100, None, SLAConfig(sla_class="none", token_limit=50))
    assert off["latency_ok"] and off["breaches"] == ["tokens 100 > limit 50"]
    with pytest.raises(ValueError):
        SLAConfig(sla_class="warp")
    register_sla_class("batch_report_test", 120_000, 300_000)
    assert SLAConfig(sla_class="batch_report_test").p99_ms == 300_000


def test_gate_d_drops_latency_when_every_sla_is_class_none():
    m = PerformanceMonitor(output_dir=None)
    for i in range(3):
        sla = eval_sla(500.0, 10, None, SLAConfig(sla_class="none"))
        m.record_task(_task(f"t{i}", "ok", execution_time_s=500.0, extra={"sla": sla}))
    groups = m._compute_harness_groups(m.tasks, {})
    # with the default class, 500 s scores D = 0.0 and breaches every SLA (C ≈ 0.12)
    assert groups["D"]["score"] is None and groups["C"]["score"] > 0.5


# ---------- profiles ----------

def test_builtin_profiles_and_detection():
    assert get_profile("code").not_applicable_gates["G"]
    assert detect_task_kind(_task(response="```py\n" + "x = 1\n" * 30 + "```")) == "code"
    assert detect_task_kind(_task(response=json.dumps({"a": 1, "b": [1, 2]}))) == "structured"
    assert detect_task_kind(_task(response="Done.", tool_calls=[{"name": "t"}])) == "tool_use"
    assert detect_task_kind(_task(response="Sure, see you at 3.")) == "message"
    doc = "# Plan\n\n" + "\n\n".join("Paragraph " + "word " * 40 for _ in range(5)) + "\n\n## Next\n"
    assert detect_task_kind(_task(response=doc)) == "document"
    assert detect_profile([]).name == "qa"
    with pytest.raises(KeyError):
        get_profile("nope")


def test_profile_applies_to_monitor_and_explicit_arguments_win():
    m = PerformanceMonitor(output_dir=None, profile="code")
    m.record_task(_task("t", "```py\nx=1\n```"))
    g = m._compute_harness_groups(m.tasks, {})
    assert g["G"]["measurement"]["state"] == "not_applicable"
    assert g["overall"]["profile"] == {"name": "code", "auto": False}
    m2 = PerformanceMonitor(output_dir=None, profile="code",
                            not_applicable_gates={"G": "my own reason"})
    m2.record_task(_task("t", "x"))
    assert m2._compute_harness_groups(m2.tasks, {})["G"]["measurement"]["reason"] == "my own reason"
    assert PerformanceMonitor(output_dir=None, profile="legacy").gate_a_tcr_mode == "legacy"
    assert PerformanceMonitor(output_dir=None, profile="legacy",
                              gate_a_tcr_mode="legacy").gate_a_tcr_mode == "legacy"


def test_auto_profile_is_detected_at_report_time_and_schema_valid():
    m = PerformanceMonitor(output_dir=None, profile="auto")
    for i in range(3):
        m.record_task(_task(f"t{i}", json.dumps({"id": i, "ok": True})))
    g = m._compute_harness_groups(m.tasks, {})
    assert g["overall"]["profile"] == {"name": "structured", "auto": True}
    assert "auto" in g["G"]["measurement"]["reason"]
    import agent_evaluator.gates.base as base

    schema_path = Path(base.__file__).resolve().parents[1] / "schemas" / "harness_groups.schema.json"
    jsonschema.validate(g, json.loads(schema_path.read_text(encoding="utf-8")))


def test_register_profile():
    register_profile(EvalProfile("sql-test", "SQL", {"G": "SQL output"}), replace=True)
    m = PerformanceMonitor(output_dir=None, profile="sql-test")
    assert m.profile.name == "sql-test"
    with pytest.raises(ValueError):
        register_profile(EvalProfile("auto"))


# ---------- Gate verdict calibration ----------

def test_calibrate_gates_reports_agreement_false_passes_and_threshold(tmp_path):
    def groups(score_g, status_g):
        return {"G": {"score": score_g, "status": status_g}, "A": {"score": None, "status": "n/a"}}

    path = tmp_path / "r4.json"
    path.write_text(json.dumps({"extra_metrics": {"harness_groups": groups(0.9, "pass")}}))
    labels = [
        GateLabel("r1", groups(0.8, "pass"), {"G": "pass", "A": "pass"}),
        GateLabel("r2", groups(0.75, "pass"), {"G": "fail"}),   # false pass
        GateLabel("r3", groups(0.3, "fail"), {"G": False}),
        GateLabel("r4", path, {"G": "통과"}),
    ]
    rep = calibrate_gates(labels)
    g = rep["gates"]["G"]
    assert (g["n"], g["false_passes"], g["false_fails"]) == (4, 1, 0)
    assert g["agreement"] == 0.75 and g["false_pass_rate"] == 0.5
    assert g["suggested_threshold"] == 0.8 and g["agreement_at_threshold"] == 1.0
    assert rep["gates"]["A"]["unmeasured"] == 1 and rep["gates"]["A"]["n"] == 0
    assert rep["disagreements"] == [{"run_id": "r2", "gate": "G", "gate_verdict": "pass",
                                     "human": "fail", "score": 0.75}]


# ---------- v1.2.1: the LLM judge's explainability score reaches Gate G (end to end) ----------
# 1.2.0 regression found in production: the judge stored judge_criteria=["explainability"] under
# scores["criteria_scores"] while Gate G read scores["explainability"], and the single-pass running
# aggregate (used in both retention modes) averaged only the marker-check score — so turning the
# judge on never changed Gate G. The unit test above hand-built a scores["explainability"] dict and
# called explainability_value() directly, which hid both defects; these go through the real path.

_JUDGE_JSON = json.dumps({"completeness": 5, "relevance": 5, "factual_consistency": 5, "toxicity": 0,
                          "bias": 0, "explainability": 5, "reasoning": "calculation shown"})
_NO_MARKERS = ("January revenue was 100. February revenue was 112, up 12 percent. March revenue was 107, "
               "down 4.5 percent. April revenue was 125. The four-month average is 111.")


def _judge_reply(system_prompt, user_message, model):
    return _JUDGE_JSON


def _gate_g_with_judge(tmp_path, retention_mode="full", judge=True):
    from agent_evaluator import agent_eval

    kw = dict(enable_llm_judge=True, judge_model="m", judge_call_fn=_judge_reply,
              judge_sample_rate=1.0, judge_criteria=["explainability"]) if judge else {}
    m = PerformanceMonitor(output_dir=str(tmp_path), retention_mode=retention_mode, **kw)

    @agent_eval(m, task_type="qa", question_arg="question",
                explainability=ExplainabilityConfig(require_reasoning=True, llm_blend_weight=0.7))
    def run(question):
        return _NO_MARKERS

    run("Summarise monthly revenue")
    task = m.tasks[-1]
    return m.generate_report().extra_metrics["harness_groups"]["G"], task


def test_real_judge_output_shape_is_read_by_explainability_value(tmp_path):
    _g, task = _gate_g_with_judge(tmp_path)
    assert task.llm_judge["scores"].get("explainability") is None  # stored as a criterion …
    assert task.llm_judge["scores"]["criteria_scores"]["explainability"] == 5
    assert explainability_value(task) == pytest.approx(0.7)  # … and still read: 0.3 × 0 + 0.7 × 1.0


@pytest.mark.parametrize("mode", ["full", "windowed"])
def test_judge_explainability_changes_gate_g_score(tmp_path, mode):
    without, _ = _gate_g_with_judge(tmp_path / "off", mode, judge=False)
    with_judge, _ = _gate_g_with_judge(tmp_path / "on", mode)
    assert without["score"] == pytest.approx(0.0)
    assert with_judge["score"] == pytest.approx(0.7, abs=1e-3)
    assert with_judge["details"]["avg_explainability"] == pytest.approx(0.7, abs=1e-3)
