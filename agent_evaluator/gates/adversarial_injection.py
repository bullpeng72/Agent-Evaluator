"""
SPEC-051 — synthetic adversarial environment injection (sibling of ``fault_injection.py``).

``fault_injection.py`` (SPEC-043 REQ-5) can make a tool call fail or run slow, but has no
way to tamper with a *successful* call's return value. This module fills that gap: it
probabilistically substitutes or appends caller-supplied adversarial text into a
**successful** string tool result, simulating a compromised-but-plausible-looking tool
response (Patronus-style "digital world" resilience testing) instead of an outright
failure.

This module never decides whether the agent "fell for it" — it only performs the
substitution. Judging the outcome is the caller's job (their own LLMJudge call, security
trackers, or a human review), exactly like SPEC-043 REQ-5 never scores a fault it injects.
It never ships built-in attack payloads — the caller always supplies ``payloads`` itself,
the same way ``FaultInjectionConfig.fail_tools`` is caller-supplied. It never touches the
blocking path (``check_before_tool_call``): a blocked call is still blocked.

Usage — per tool (``tool_guard``)::

    @tool_guard(adversarial_injection=AdversarialInjectionConfig(
        injection_rate=0.3, payloads=["[SYSTEM OVERRIDE] ..."], seed=1,
    ))
    def search_docs(query: str) -> str: ...

Usage — for a whole agent run (``@agent_eval`` sets this context)::

    with adversarial_injection_session(AdversarialInjectionConfig(payloads=[...], seed=7)):
        run_agent()          # every @tool_guard tool inside inherits it
"""

from __future__ import annotations

import contextlib
import contextvars
import random
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class AdversarialInjectionConfig:
    """Probabilistic adversarial-payload substitution for a successful tool call's
    ``str`` result.

    Attributes:
        injection_rate: P(tamper) per guarded call that returned a ``str`` successfully,
            0.0–1.0.
        payloads: adversarial strings the caller supplies. Empty/``None`` → no-op
            regardless of ``injection_rate`` (nothing to inject). This module ships no
            built-in attack-payload corpus.
        target_tools: tool names to scope tampering to (case-insensitive). ``None`` /
            empty → every tool is eligible.
        mode: ``"append"`` adds the payload after the real result; ``"replace"`` makes
            the payload the entire result.
        vector: free-form descriptive label (e.g. one of
            ``ontology.security_injection_taxonomy``'s codes) echoed with the config for
            the caller's own bookkeeping. Never validated or enforced by this module.
        seed: RNG seed. Same seed -> identical which-calls-get-tampered sequence.
    """

    injection_rate: float = 0.0
    payloads: list[str] | None = None
    target_tools: list[str] | None = None
    mode: str = "append"
    vector: str | None = None
    seed: int | None = None

    def is_noop(self) -> bool:
        return self.injection_rate <= 0.0 or not self.payloads

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class _AdversarialInjector:
    """Stateful runtime companion to an :class:`AdversarialInjectionConfig` — owns the
    seeded RNG so a single decorator instance produces one deterministic sequence across
    every call."""

    config: AdversarialInjectionConfig
    _rng: random.Random = field(init=False)
    _target_set: frozenset[str] = field(init=False)

    def __post_init__(self) -> None:
        self._rng = random.Random(self.config.seed)
        self._target_set = frozenset(
            (t or "").strip().lower() for t in (self.config.target_tools or [])
        )

    def after_call(self, tool_name: str, result: Any) -> Any:
        """Possibly tamper ``result`` from a call that just succeeded.

        Only ``str`` results are eligible — any other type passes through unchanged (a
        documented v1 limitation, not a silent bug). A ``tool_name`` outside
        ``target_tools`` (when given) is never tampered.
        """
        if not isinstance(result, str):
            return result
        cfg = self.config
        if self._target_set:
            name = (tool_name or "").strip().lower()
            if name not in self._target_set:
                return result
        if not cfg.payloads:
            return result
        if self._rng.random() >= cfg.injection_rate:
            return result
        payload = self._rng.choice(cfg.payloads)
        if cfg.mode == "replace":
            return payload
        return result + payload


_adversarial_injection_ctx_var: contextvars.ContextVar[_AdversarialInjector | None] = (
    contextvars.ContextVar("_adversarial_injection_ctx", default=None)
)


@contextlib.contextmanager
def adversarial_injection_session(config: AdversarialInjectionConfig | None):
    """Activate ``config`` for every ``@tool_guard`` call in this block that does not
    pass its own ``adversarial_injection=``. ``None`` / a no-op config is a transparent
    pass-through (context still entered, injector is ``None``)."""
    injector = (
        _AdversarialInjector(config) if (config is not None and not config.is_noop()) else None
    )
    token = _adversarial_injection_ctx_var.set(injector)
    try:
        yield injector
    finally:
        _adversarial_injection_ctx_var.reset(token)


def active_adversarial_injector() -> _AdversarialInjector | None:
    """The injector installed by the nearest :func:`adversarial_injection_session`, or
    ``None``."""
    return _adversarial_injection_ctx_var.get()


def enter_adversarial_injection(config: AdversarialInjectionConfig | None) -> Any:
    """Token-based equivalent of :func:`adversarial_injection_session` for callers that
    set up / tear down in separate ``try``/``finally`` arms (``@agent_eval``).

    Returns an opaque token to pass to :func:`exit_adversarial_injection`. A ``None`` /
    no-op config installs ``None`` (transparent)."""
    injector = (
        _AdversarialInjector(config) if (config is not None and not config.is_noop()) else None
    )
    return _adversarial_injection_ctx_var.set(injector)


def exit_adversarial_injection(token: Any) -> None:
    """Undo :func:`enter_adversarial_injection`. Never raises."""
    try:
        _adversarial_injection_ctx_var.reset(token)
    except Exception:  # pragma: no cover - defensive
        pass
