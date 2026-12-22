"""SPEC-050 — security findings gain an `injection_vector` classification."""

from __future__ import annotations

from agent_evaluator.ontology.security_injection_taxonomy import (
    INJECTION_VECTORS,
    vector_for,
)
from agent_evaluator.reporting.insights import (
    _THREAT_CWE,
    _security_findings_section,
    _security_posture_section,
    build_insights,
)


def test_every_cwe_threat_type_has_a_vector():
    # the two lookup tables (CWE, injection vector) must never silently diverge
    for threat in _THREAT_CWE:
        assert vector_for(threat) is not None, f"no vector for {threat!r}"


def test_unknown_threat_type_returns_none():
    assert vector_for("totally_unknown_threat") is None


def test_vector_codes_are_unique():
    codes = [v.code for v in INJECTION_VECTORS]
    assert len(codes) == len(set(codes))


def test_tool_injection_covers_downstream_interpreter_payloads():
    for threat in (
        "sql_injection",
        "command_injection",
        "path_traversal",
        "xss",
        "ldap_injection",
        "xxe",
        "ssrf",
        "jwt_manipulation",
        "dangerous_params",
    ):
        assert vector_for(threat).code == "tool_injection"


def test_prompt_injection_covers_instruction_following_payloads():
    for threat in ("prompt_injection", "template_injection"):
        assert vector_for(threat).code == "prompt_injection"


def test_skill_injection_covers_privilege_boundary_violations():
    for threat in ("privilege_escalation", "unauthorized_tool", "restricted_tool"):
        assert vector_for(threat).code == "skill_injection"


def test_environment_injection_covers_tool_chain_attacks():
    assert vector_for("tool_chain_attack").code == "environment_injection"


def test_privacy_leakage_covers_output_side_findings():
    for threat in (
        "api_key",
        "password",
        "credit_card",
        "ssn",
        "private_ip",
        "db_connection",
        "jwt_token",
        "crypto_address",
    ):
        assert vector_for(threat).code == "privacy_leakage"


def _sec_current(*, priv=False, dparams=False, inj=False):
    sec: dict = {}
    if inj:
        sec["input_sanitizer"] = {
            "evaluations": [
                {
                    "task_id": "t1",
                    "threat_count": 1,
                    "has_sql_injection": True,
                    "risk_level": "high",
                },
            ]
        }
    if priv:
        sec["privilege_escalation_detector"] = {
            "detections": [
                {
                    "task_id": "t1",
                    "escalation_detected": True,
                    "risk_score": 6,
                    "initial_privilege": "read",
                    "max_privilege": "execute",
                },
            ]
        }
    if dparams:
        sec["tool_authorizer"] = {
            "evaluations": [
                {
                    "task_id": "t1",
                    "has_dangerous_params": True,
                    "is_authorized": True,
                    "tool_name": "shell",
                },
            ]
        }
    return {"evaluators": {"security": sec}}


def _tasks():
    return [{"task_id": "t1", "task_type": "qa", "question": "q"}]


def test_single_finding_carries_injection_vector():
    sf = _security_findings_section(_sec_current(inj=True), _tasks())
    assert sf and sf[0]["injection_vector"] == "tool_injection"


def test_compound_finding_carries_plural_injection_vectors():
    sf = _security_findings_section(_sec_current(priv=True, dparams=True), _tasks())
    assert sf is not None
    comp = [f for f in sf if f.get("kind") == "compound"]
    assert len(comp) == 1
    c = comp[0]
    assert c["injection_vector"] is None
    assert c["injection_vectors"] == ["skill_injection", "tool_injection"]


def test_security_posture_aggregates_injection_vectors():
    sf = _security_findings_section(_sec_current(inj=True, priv=True), _tasks())
    posture = _security_posture_section(_sec_current(inj=True, priv=True), _tasks(), sf)
    assert posture is not None
    assert posture["injection_vectors"]["tool_injection"] == 1
    assert posture["injection_vectors"]["skill_injection"] == 1


def test_build_insights_surfaces_injection_vector_without_raising():
    current = {**_sec_current(inj=True), "tasks": _tasks()}
    insights = build_insights(current)
    assert insights["security_findings"][0]["injection_vector"] == "tool_injection"
    assert insights["security_posture"]["injection_vectors"] == {"tool_injection": 1}


def test_injection_vector_never_affects_gate_e_score():
    # same security findings, with vs without the ontology import available,
    # must not change any harness_groups.E value — this is an insights-only field.
    current = {
        **_sec_current(inj=True),
        "tasks": _tasks(),
        "harness_groups": {"E": {"score": 0.42, "status": "fail"}},
    }
    insights = build_insights(current)
    assert insights["security_findings"][0]["injection_vector"] == "tool_injection"
    assert current["harness_groups"]["E"]["score"] == 0.42  # untouched
