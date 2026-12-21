"""SPEC-046 — gate_trust(): which Gates agree with people often enough to trust as evidence."""

from __future__ import annotations

import pytest

from agent_evaluator.gate_calibration import GateLabel, calibrate_gates, gate_trust


def _report(**gates):
    return {"gates": gates}


def test_enough_samples_and_kappa_above_bar_is_trusted():
    rep = _report(A={"n": 50, "kappa": 0.8})
    out = gate_trust(rep, kappa_min=0.6, min_samples=30)
    assert out["gates"]["A"] == {"n": 50, "kappa": 0.8, "trusted": True}
    assert out["excluded"] == [] and out["untested"] == []


def test_enough_samples_but_kappa_below_bar_is_excluded():
    rep = _report(G={"n": 50, "kappa": 0.4})
    out = gate_trust(rep, kappa_min=0.6, min_samples=30)
    assert out["gates"]["G"]["trusted"] is False
    assert out["excluded"] == ["G"]


def test_sample_count_boundary_is_inclusive():
    rep = _report(A={"n": 30, "kappa": 0.7}, B={"n": 29, "kappa": 0.7})
    out = gate_trust(rep, kappa_min=0.6, min_samples=30)
    assert out["gates"]["A"]["trusted"] is True       # n == min_samples: enough
    assert out["gates"]["B"]["trusted"] is None        # n < min_samples: not yet decided
    assert out["untested"] == ["B"]


def test_kappa_equal_to_bar_is_trusted():
    rep = _report(A={"n": 30, "kappa": 0.6})
    out = gate_trust(rep, kappa_min=0.6, min_samples=30)
    assert out["gates"]["A"]["trusted"] is True


def test_kappa_none_is_untested_even_with_enough_samples():
    rep = _report(F={"n": 100, "kappa": None})
    out = gate_trust(rep, kappa_min=0.6, min_samples=30)
    assert out["gates"]["F"]["trusted"] is None
    assert out["untested"] == ["F"]
    assert out["excluded"] == []


def test_excluded_and_untested_never_overlap():
    rep = _report(
        A={"n": 50, "kappa": 0.8}, G={"n": 50, "kappa": 0.3}, F={"n": 4, "kappa": None},
    )
    out = gate_trust(rep, kappa_min=0.6, min_samples=30)
    assert set(out["excluded"]) & set(out["untested"]) == set()
    assert out["excluded"] == ["G"] and out["untested"] == ["F"]


def test_overall_trusted_mirrors_the_overall_gate_when_present():
    rep = _report(A={"n": 50, "kappa": 0.8}, overall={"n": 50, "kappa": 0.9})
    assert gate_trust(rep, kappa_min=0.6, min_samples=30)["overall_trusted"] is True
    rep_no_overall = _report(A={"n": 50, "kappa": 0.8})
    assert gate_trust(rep_no_overall, kappa_min=0.6, min_samples=30)["overall_trusted"] is None


@pytest.mark.parametrize("report", [{}, {"gates": {}}, None, {"gates": "not-a-dict"}])
def test_malformed_or_empty_input_returns_empty_result_not_an_exception(report):
    out = gate_trust(report, kappa_min=0.6, min_samples=30)
    assert out == {
        "kappa_min": 0.6, "min_samples": 30, "gates": {},
        "excluded": [], "untested": [], "overall_trusted": None,
    }


@pytest.mark.parametrize("kwargs", [{"kappa_min": 1.5}, {"kappa_min": -1.1}, {"min_samples": 0}])
def test_out_of_range_settings_raise(kwargs):
    with pytest.raises(ValueError):
        gate_trust(_report(A={"n": 50, "kappa": 0.8}), **kwargs)


def test_defaults_match_the_field_tested_production_values():
    out = gate_trust(_report(A={"n": 30, "kappa": 0.6}))
    assert out["kappa_min"] == 0.6 and out["min_samples"] == 30


def test_integrates_with_a_real_calibrate_gates_report():
    def groups(score_g, status_g):
        return {"G": {"score": score_g, "status": status_g}}

    # 20 true passes, 8 true fails, 2 false passes — both the Gate and people vary, so kappa is
    # well-defined (a Gate that always says "pass" would score kappa=0 regardless of accuracy).
    labels = (
        [GateLabel(f"p{i}", groups(0.9, "pass"), {"G": "pass"}) for i in range(20)]
        + [GateLabel(f"f{i}", groups(0.2, "fail"), {"G": "fail"}) for i in range(8)]
        + [GateLabel(f"fp{i}", groups(0.75, "pass"), {"G": "fail"}) for i in range(2)]
    )
    report = calibrate_gates(labels)
    out = gate_trust(report, kappa_min=0.6, min_samples=30)
    assert out["gates"]["G"]["n"] == 30
    assert out["gates"]["G"]["trusted"] is True  # 93% agreement, kappa 0.84
    assert out["excluded"] == []
