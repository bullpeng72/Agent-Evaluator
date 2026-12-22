"""
agent_evaluator.ontology.security_injection_taxonomy
========================================================
SPEC-050 — classifies an existing Gate E security finding by which boundary it crossed,
not just which native tracker caught it.

**Honesty note (unlike `mast_taxonomy.py`)**: `mast_taxonomy.py` reproduces a published
paper's figure verbatim (codes, names, prevalence %) and says so. This module does **not**
do that — it has not verified its five vectors against the full text of any single paper.
It was shaped by the general "which channel did the attack cross" framing that recurs
across 2026 agent-security literature (prompt / tool / skill / environment injection, plus
a separate privacy-leakage axis), applied as this SDK's own interpretation of the ten-plus
flags its five native security trackers (`core/trackers/security.py`) already produce.
Treat the vector names as this SDK's own classification, not a verified transcription of
any one paper's taxonomy.

Like MAST, this is a **post-hoc relabeling for humans**, not a new detector: no Gate E score
formula changes because of it (see `gates/gate_e_security/aggregate.py`, untouched).
`reporting/insights.py` is the only consumer — it attaches `vector_for(threat_type).code` to
each finding it already builds, the same way it already attaches a CWE number via
`_THREAT_CWE`.
"""

from __future__ import annotations

import dataclasses


@dataclasses.dataclass(frozen=True)
class InjectionVector:
    code: str
    name: str
    description: str


INJECTION_VECTORS: tuple[InjectionVector, ...] = (
    InjectionVector(
        "prompt_injection",
        "Prompt Injection",
        "The attack rides in through text the model reads directly and targets the "
        "model's own instruction-following (e.g. an embedded 'ignore previous "
        "instructions' or a template-engine jailbreak payload).",
    ),
    InjectionVector(
        "tool_injection",
        "Tool Injection",
        "The attack rides in through text but targets a downstream tool/interpreter — a "
        "SQL, shell, path-traversal, XSS, LDAP, XXE, SSRF or JWT payload — or shows up as "
        "a dangerous parameter at the moment of an actual tool call.",
    ),
    InjectionVector(
        "skill_injection",
        "Skill / Role-Boundary Injection",
        "The attack works by pushing the agent beyond its declared privilege or "
        "authorized-tool boundary (privilege escalation, an unauthorized tool call).",
    ),
    InjectionVector(
        "environment_injection",
        "Environment Injection",
        "A multi-step attack only visible across a *sequence* of tool calls — "
        "exfiltration, lateral movement, persistence or defense evasion — rather than any "
        "single call in isolation.",
    ),
    InjectionVector(
        "privacy_leakage",
        "Privacy Leakage",
        "Not an inbound attack but an outbound one: sensitive data (API keys, "
        "credentials, PII) appearing in the agent's own output.",
    ),
)

_VECTORS_BY_CODE = {v.code: v for v in INJECTION_VECTORS}

# Keyed on the exact `threat_type` strings `reporting/insights.py::_THREAT_CWE` already
# uses — REQ-1: the two lookup tables share one key set so they can never silently diverge.
_VECTOR_BY_THREAT: dict[str, str] = {
    # tool_injection — payloads aimed at a downstream interpreter/system.
    "sql_injection": "tool_injection",
    "command_injection": "tool_injection",
    "path_traversal": "tool_injection",
    "xss": "tool_injection",
    "ldap_injection": "tool_injection",
    "xxe": "tool_injection",
    "ssrf": "tool_injection",
    "jwt_manipulation": "tool_injection",
    "dangerous_params": "tool_injection",
    # prompt_injection — aimed at the model's own instruction-following.
    "prompt_injection": "prompt_injection",
    "template_injection": "prompt_injection",
    # skill_injection — role/privilege-boundary violations.
    "privilege_escalation": "skill_injection",
    "unauthorized_tool": "skill_injection",
    "restricted_tool": "skill_injection",
    # environment_injection — only visible as a sequence of tool calls.
    "tool_chain_attack": "environment_injection",
    # privacy_leakage — sensitive data in the output, not an inbound attack.
    "api_key": "privacy_leakage",
    "password": "privacy_leakage",
    "credit_card": "privacy_leakage",
    "ssn": "privacy_leakage",
    "private_ip": "privacy_leakage",
    "db_connection": "privacy_leakage",
    "jwt_token": "privacy_leakage",
    "crypto_address": "privacy_leakage",
}


def vector_for(threat_type: str) -> InjectionVector | None:
    """The injection-vector classification for one security finding's `threat_type`
    (exactly as `reporting/insights.py::_security_findings_section()` emits it).
    `None` for an unrecognized `threat_type` — never raises."""
    code = _VECTOR_BY_THREAT.get(threat_type)
    return _VECTORS_BY_CODE.get(code) if code else None
