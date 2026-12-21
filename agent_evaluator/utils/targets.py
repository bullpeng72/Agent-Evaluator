"""
User-defined targets / SLOs (SPEC-041 P43).

A project can pin its *own* pass bar per gate and for TCR / accuracy / cost, so
every "below target" statement in the insight layer, the report and
``agent-eval gate`` measures against that bar instead of the built-in 0.7.

Format — ``.aoo/targets.json`` (all keys optional)::

    {
      "gate_default": 0.75,
      "gates": {"A": 0.85, "E": 0.95},
      "tcr_pct": 90,
      "accuracy_pct": 75,
      "cost_per_task_usd": 0.03,
      "note": "team SLO for the support agent",
      "overrides": [
        {"provider": "ollama", "gates": {"D": 0.0}, "gate_default": 0.6},
        {"pipeline_template_id": "3", "gates": {"D": 0.5}}
      ]
    }

A deployment with more than one model provider or pipeline template often needs a
different bar per scope — a local model's Gate D (performance) bar isn't the cloud
model's. ``overrides`` is a list of scoped patches, each keyed by exactly one of
``provider`` / ``pipeline_template_id`` plus any of the same fields as the top level
(``gates`` deep-merged, everything else replaced). :func:`resolve_targets` flattens
one run's effective targets — base < matching provider override < matching pipeline
override (later wins) — into a plain dict with the same shape as the base file, so
every existing reader (:func:`gate_target`, :func:`is_user_defined`, the insight
layer) needs no change to become scope-aware: call :func:`resolve_targets` once at
load time and pass its result everywhere :func:`load_targets`'s result went before.

Pure stdlib; every reader tolerates a missing / malformed file (returns ``None``).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DEFAULT_TARGETS_PATH = ".aoo/targets.json"

_GATE_KEYS = set("ABCDEFG")
_SCALAR_KEYS = {"gate_default", "tcr_pct", "accuracy_pct", "cost_per_task_usd"}
_SCOPE_KEYS = ("provider", "pipeline_template_id")


def _coerce_fields(d: dict[str, Any]) -> dict[str, Any]:
    """Scalar + gates + note fields only — shared by the top level and every
    override scope (an override never carries its own nested ``overrides``)."""
    out: dict[str, Any] = {}
    for k in _SCALAR_KEYS:
        v = d.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = float(v)
    gates = d.get("gates")
    if isinstance(gates, dict):
        g: dict[str, float] = {}
        for gk, gv in gates.items():
            if str(gk).upper() in _GATE_KEYS and isinstance(gv, (int, float)) \
                    and not isinstance(gv, bool):
                v = float(gv)
                # 0.0 is a meaningful bar ("don't enforce this gate" — e.g. a local
                # model's Gate D override) and must not be dropped as falsy/unset.
                if 0.0 <= v <= 1.0:
                    g[str(gk).upper()] = v
        if g:
            out["gates"] = g
    if isinstance(d.get("note"), str):
        out["note"] = d["note"][:200]
    return out


def _coerce_override(d: Any) -> dict[str, Any] | None:
    """One ``overrides[]`` entry: exactly the scope key(s) given plus its fields.
    Dropped entirely if it has no scope key or no field it would actually change."""
    if not isinstance(d, dict):
        return None
    scope: dict[str, Any] = {}
    provider = d.get("provider")
    if isinstance(provider, str) and provider.strip():
        scope["provider"] = provider.strip()
    ptid = d.get("pipeline_template_id")
    if isinstance(ptid, (int, str)) and not isinstance(ptid, bool) and str(ptid).strip():
        scope["pipeline_template_id"] = str(ptid).strip()
    if not scope:
        return None
    fields = _coerce_fields(d)
    if not fields:
        return None
    return {**scope, **fields}


def _coerce(d: Any) -> dict[str, Any] | None:
    """Keep only recognised keys, coerce to float, drop anything out of range."""
    if not isinstance(d, dict):
        return None
    out = _coerce_fields(d)
    overrides_raw = d.get("overrides")
    if isinstance(overrides_raw, list):
        overrides = [o for o in (_coerce_override(e) for e in overrides_raw) if o]
        if overrides:
            out["overrides"] = overrides
    return out or None


def load_targets(path: str | Path = DEFAULT_TARGETS_PATH) -> dict[str, Any] | None:
    """Read + validate the targets file. ``None`` when absent or unusable."""
    try:
        p = Path(path)
        if not p.is_file():
            return None
        return _coerce(json.loads(p.read_text(encoding="utf-8")))
    except Exception:  # pragma: no cover - defensive
        return None


def save_targets(
    targets: dict[str, Any],
    path: str | Path = DEFAULT_TARGETS_PATH,
    *,
    provider: str | None = None,
    pipeline_template_id: str | int | None = None,
) -> dict[str, Any]:
    """Merge ``targets`` into the file and write it back. Returns the resolved dict
    (unscoped shape — call :func:`resolve_targets` to read it back for one scope).

    With neither ``provider`` nor ``pipeline_template_id``: merges into the top level
    (shallow; ``gates`` deep-merged) — unchanged from before overrides existed.

    With exactly one of them: merges into the matching ``overrides[]`` entry instead
    (creating it if no entry for that scope exists yet). Giving both is rejected —
    an override is scoped by one dimension at a time.
    """
    if provider is not None and pipeline_template_id is not None:
        raise ValueError("save_targets: set at most one of provider / pipeline_template_id")
    cur = load_targets(path) or {}

    if provider is None and pipeline_template_id is None:
        merged: dict[str, Any] = dict(cur)
        for k, v in (targets or {}).items():
            if k == "gates" and isinstance(v, dict):
                merged["gates"] = {**merged.get("gates", {}), **v}
            else:
                merged[k] = v
    else:
        scope_key = "provider" if provider is not None else "pipeline_template_id"
        scope_val = provider if provider is not None else str(pipeline_template_id)
        overrides = [dict(o) for o in (cur.get("overrides") or [])]
        idx = next(
            (i for i, o in enumerate(overrides) if o.get(scope_key) == scope_val), None,
        )
        if idx is None:
            overrides.append({scope_key: scope_val, **(targets or {})})
        else:
            for k, v in (targets or {}).items():
                if k == "gates" and isinstance(v, dict):
                    overrides[idx]["gates"] = {**overrides[idx].get("gates", {}), **v}
                else:
                    overrides[idx][k] = v
        merged = dict(cur)
        merged["overrides"] = overrides

    resolved = _coerce(merged) or {}
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(resolved, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return resolved


def clear_target_override(
    path: str | Path = DEFAULT_TARGETS_PATH,
    *,
    provider: str | None = None,
    pipeline_template_id: str | int | None = None,
) -> dict[str, Any]:
    """Remove one scoped override (matched the same way :func:`save_targets` does)
    and write the file back. No-op (but still rewrites the validated file) if no
    override matches that scope."""
    if provider is not None and pipeline_template_id is not None:
        raise ValueError(
            "clear_target_override: set at most one of provider / pipeline_template_id"
        )
    if provider is None and pipeline_template_id is None:
        raise ValueError("clear_target_override: provider or pipeline_template_id is required")
    scope_key = "provider" if provider is not None else "pipeline_template_id"
    scope_val = provider if provider is not None else str(pipeline_template_id)
    cur = load_targets(path) or {}
    overrides = [o for o in (cur.get("overrides") or []) if o.get(scope_key) != scope_val]
    merged = dict(cur)
    if overrides:
        merged["overrides"] = overrides
    else:
        merged.pop("overrides", None)
    resolved = _coerce(merged) or {}
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(resolved, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return resolved


def resolve_targets(
    targets: dict[str, Any] | None,
    *,
    provider: str | None = None,
    pipeline_template_id: str | int | None = None,
) -> dict[str, Any] | None:
    """Flatten ``targets`` for one run's scope into a plain dict with no
    ``overrides`` key — the same shape :func:`load_targets` returned before
    overrides existed, so every existing consumer needs no change.

    Priority: base < matching provider override < matching pipeline override
    (a pipeline override wins over a provider override when both match — call
    with only the dimension that applies if you want the other left alone).
    """
    if not targets:
        return targets
    result = {k: v for k, v in targets.items() if k != "overrides"}
    overrides = targets.get("overrides")
    if not isinstance(overrides, list):
        return result or None

    for scope_key, scope_val in (
        ("provider", provider),
        ("pipeline_template_id",
         str(pipeline_template_id) if pipeline_template_id is not None else None),
    ):
        if scope_val is None:
            continue
        for o in overrides:
            if o.get(scope_key) != scope_val:
                continue
            for k, v in o.items():
                if k in _SCOPE_KEYS:
                    continue
                if k == "gates" and isinstance(v, dict):
                    result["gates"] = {**result.get("gates", {}), **v}
                else:
                    result[k] = v
    return result or None


def gate_target(targets: dict[str, Any] | None, gate: str, default: float = 0.7) -> float:
    """The pass bar for ``gate`` — per-gate override, else ``gate_default``, else
    the SDK default. Pass an already-:func:`resolve_targets`-flattened dict if the
    run is scoped to a provider/pipeline."""
    if not targets:
        return default
    per = (targets.get("gates") or {}).get(str(gate).upper())
    if isinstance(per, (int, float)):
        return float(per)
    gd = targets.get("gate_default")
    return float(gd) if isinstance(gd, (int, float)) else default


def is_user_defined(targets: dict[str, Any] | None) -> bool:
    return bool(targets) and (
        "gates" in targets or "gate_default" in targets
        or "tcr_pct" in targets or "accuracy_pct" in targets
        or "cost_per_task_usd" in targets or bool(targets.get("overrides"))
    )
