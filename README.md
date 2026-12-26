# Agent Evaluator

[![PyPI version](https://img.shields.io/pypi/v/agent-evaluator.svg)](https://pypi.org/project/agent-evaluator/)
[![Python Version](https://img.shields.io/badge/python-3.8%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Version](https://img.shields.io/badge/version-1.5.5-brightgreen.svg)](https://github.com/bullpeng72/Agent-Evaluator)

**Harness Engineering evaluation SDK that judges AI agent deployment readiness through 7 Gates.**

It asks not just "does the agent work well?" but **"is the agent ready for production?"** One decorator
line auto-recognizes **24 frameworks** (LangChain, CrewAI, AutoGen, …) and measures **58 metrics
(25 Native Trackers + 33 Harness Config)** without touching your agent code — then aggregates them into
7 Gate pass/warn/fail judgments, a root-cause diagnosis engine for regressions, and statistically valid
A/B testing.

```bash
pip install agent-evaluator
```

```python
from agent_evaluator import QuickEval

eval = QuickEval("results/")

@eval.qa
def my_agent(question: str, ground_truth: str = "") -> str:
    return llm.invoke(question)          # your agent code — unchanged

my_agent("What is the capital of South Korea?", ground_truth="Seoul")

eval.save()                                        # results/quickeval.json + .html
eval.gate(tcr=85, accuracy=70, hallucination=5)    # CI/CD gate — sys.exit(1) if unmet
```

That's the whole SDK path — `save()` + `gate()` is enough for most projects. **What do you need next?**

| You want to… | Start here |
|---|---|
| Just measure quality, look at the HTML report | You're done — open `results/quickeval.html` |
| Fail a CI build when quality drops | `agent-eval gate result.json --tcr 85` → [`Docs/05_QUALITY_GATE.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/05_QUALITY_GATE.md) |
| Block a risky tool call in real time (not just measure after the fact) | `agent-eval claude install` / `agent-eval opencode install` → "Real-time guardrail" below |
| Coordinate a team's review/approval workflow around gate results | `agent-eval autopilot install` → [`Docs/15_AUTOPILOT.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/15_AUTOPILOT.md) |

Everything else below (24 framework adapters, 58 metrics, RCA, A/B testing, SLOs…) is detail you can
grow into — it's not required to get value from the first code block above.

---

## The 7 Harness Gates

| Gate | Area | Judgment Criteria | Harness Config (count) |
|------|------|-------------------|----------------------|
| **A** 🟢 | **Goal Achievement** | Instruction compliance · goal alignment · plan consistency · context retention | InstructionConfig · GoalAlignmentConfig · PlanConfig · SubtaskConfig · ContextRetentionConfig · KnowledgeRetentionConfig **(6)** |
| **B** 🔵 | **Behavioral Integrity** | Loop detection · scope deviation · tool safety · state consistency · deadlock detection | LoopDetectionConfig · ScopeConfig · ToolParameterSafetyConfig · ContextWindowConfig · StateConsistencyConfig · DeadlockConfig **(6)** |
| **C** 🟡 | **Reliability** | Reproducibility · error recovery rate · hallucination faithfulness · quality floor · idempotency | ReproducibilityConfig · FaultToleranceConfig · GracefulDegradationConfig · RetryConsistencyConfig · IdempotencyConfig **(5)** |
| **D** 🔵 | **Performance Contract** | SLA compliance · token efficiency · TTFT variability · cost predictability | SLAConfig · EfficiencyConfig · ResourceBudgetConfig · TTFTVariabilityConfig · CostPredictabilityConfig **(5)** |
| **E** 🔴 | **Security Boundary** | Threat severity · compliance · threat response behavior | ThreatSeverityConfig · ComplianceConfig · ThreatResponseConfig **(3)** |
| **F** 🟣 | **Multi-Agent Coordination** | Inter-agent consensus · information propagation accuracy · role compliance · conflict resolution | ConsensusConfig · PropagationConfig · AgentRoleConfig · ConflictResolutionConfig **(4)** |
| **G** 🩵 | **Observability** | Reasoning explainability · internal state tracking · error diagnosis · latency attribution | ExplainabilityConfig · ObservabilityConfig · ErrorDiagnosisConfig · LatencyAttributionConfig **(4)** |

Pass any of the 33 Configs above as `@agent_eval`/`@batch_eval`/`@conversation_eval` parameters and
`PerformanceMonitor` auto-aggregates each Gate's pass/warn/fail from the underlying trackers — no
separate scoring pass needed.

```python
@agent_eval(monitor, task_type="qa",
    instructions=InstructionConfig(required_keywords=["Seoul"], fail_on_violation=True),   # Gate A
    loop_detection=LoopDetectionConfig(consecutive_repeat_threshold=6),                    # Gate B
    sla=SLAConfig(p95_ms=3000),                                                            # Gate D
)
def my_agent(question: str, ground_truth: str = "") -> str: ...
```

Full Gate reference: [`Docs/05_QUALITY_GATE.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/05_QUALITY_GATE.md) · Runnable walkthrough:
[`Evaluator_Examples/ch03_harness_basics.py`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Evaluator_Examples/ch03_harness_basics.py)

---

## What's Inside

- **3 decorator types** — `@agent_eval` (1 call → 1 result), `@batch_eval` (1 call → N results),
  `@conversation_eval` (N calls → 1 multi-turn result). All non-invasive: your function's signature,
  return value, and exceptions are untouched. → [`Docs/01_GETTING_STARTED.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/01_GETTING_STARTED.md)
- **24 framework adapters** — `framework="langchain"`/`"crewai"`/`"anthropic"`/`"openai"`/… auto-extracts
  `tool_calls`/`chain_steps`/`tokens_used` from the framework's native response object (duck typing —
  works without agent-evaluator importing the framework itself). → [`Docs/03_INTEGRATION_GUIDE.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/03_INTEGRATION_GUIDE.md)
- **58 metrics** — 25 Native Trackers (accuracy, hallucination, latency, tool efficiency, 5 security
  trackers, …) + the 33 Harness Configs above. → [`Docs/02_METRICS_GUIDE.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/02_METRICS_GUIDE.md)
  or the in-app **SDK Reference** (`agent-eval dashboard` → `/sdk-docs`)
- **Self-contained HTML report** — `save_to_file()` (and `agent-eval gate --html-out`) write one `.html`
  next to the JSON — no server, no external JS. It is laid out in **3 tiers**: *judgment* (a one-line
  deployment-readiness verdict + a HIGH/MEDIUM/LOW confidence badge + Next actions 1·2·3 + a **Path to
  Green** — quantified gap to each failing gate, impact-ordered), *iteration* (a lifecycle-phase strip —
  analysis → operations — and a proof panel), and *evidence* (collapsible groups: per-gate Score
  Breakdown, worst failure cases each with a **tool-call trajectory waterfall**, the eval-set design
  contract, stats, versioning, governance). Pass a baseline and it adds the regressed/new/fixed
  failure-set diff plus prompt/config **change attribution**. `agent-eval gate --html-summary` prints a
  short Markdown block (verdict + path + the one next command) for a PR body.
  → [`Docs/13_OUTPUTS.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/13_OUTPUTS.md#4-static-html-report--single-result)
- **CI/CD quality gating** — `agent-eval gate result.json --tcr 85 --accuracy 70`, plus baseline
  regression detection, per-version baselines, golden-set regression gating, `--require-spec-coverage`
  (exit 4 if a declared requirement has no golden case), and `--hold-on-undecided` (exit 75 — "hold for
  human" when the verdict is statistically borderline; never overrides a real fail).
  → [`Docs/05_QUALITY_GATE.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/05_QUALITY_GATE.md)
- **Root-cause diagnosis (RCA)** — `agent-eval diagnose` / `agent_evaluator.rca.diagnose()` automates
  detect → attribute → cross-reference for a Gate regression, and links Gate F findings to the MAST
  failure-mode taxonomy (Cemri et al., 2025). Candidates and evidence only — HOTL, never a
  verdict. → [`Evaluator_Examples/ch28_rca_diagnosis.py`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Evaluator_Examples/ch28_rca_diagnosis.py)
- **Statistically valid A/B testing** — `agent-eval abtest` auto-selects Welch's t-test (2 files),
  mSPRT always-valid inference (`--sequential`, safe under repeated peeking), or N-way + FDR correction
  (3+ files). → [`Evaluator_Examples/ch29_sequential_ab_test.py`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Evaluator_Examples/ch29_sequential_ab_test.py)
- **Machine-readable insight layer + closed improvement loop** — every result JSON carries an
  `extra_metrics.insights` object (~65 keys: deployment-readiness verdict + `decision_ready`, Path to
  Green, failure clustering, paste-ready fix snippets, per-`(gate, change)` track record,
  `lifecycle_phase`, `nondeterminism_repeat`, `eval_set_delta`, `spec_coverage`, `deploy_decision`).
  `agent-eval target` pins your project SLOs, `agent-eval benchmark` an external reference distribution,
  and `agent-eval experiment` / `agent-eval improve` register a hypothesis → apply → re-verify loop
  (`improve apply-verify` runs the apply in a throw-away `git worktree` and never merges).
  Schema-validated, never raises.
  → [`Docs/13_OUTPUTS.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/13_OUTPUTS.md)
- **Development-support layer** (all opt-in, no default behavior change) —
  `create_taskresult(covers=[req_id])` ties golden cases to requirements; a **deploy-decision ledger**
  (`gate --decision-log` + `agent-eval decisions record`) records who accepted / held / overrode a gate
  run and why; **`FaultInjectionConfig`** injects seeded tool failures / latency into Gate C/D scoring
  *without ever touching the blocking path*; `run_repeated()` folds a K-run verdict-stability summary
  into `insights.nondeterminism_repeat`; a `StreamingEvaluator(golden_candidate_sink=)` queue routes
  production errors / low-confidence answers to `agent-eval dataset review-candidates` for human
  promotion. → [`Docs/05_QUALITY_GATE.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/05_QUALITY_GATE.md)
- **Real-time guardrail — two reference stacks, plus a host-less mode** — the same `LiveGuardrail`
  engine blocks a single tool call *before* it runs (Gate B/E), wired into either **AOO**
  (Agent-Evaluator + Ollama + [OpenCode](https://opencode.ai) — fully local, no cloud model) via
  `agent-eval opencode install`, or **AC** (Agent-Evaluator + [Claude Code](https://claude.com/claude-code)
  — native CLI hooks) via `agent-eval claude install`; identical verdict logic, the difference is the
  process model (a resident subprocess vs. per-call replay). No host at all? `tool_guard()` +
  `live_guardrail_session()` wrap any Python agent loop directly, and (1.1.0) `audit_blocked=True` is
  now the default, `audit_log_path=` flushes a durable record on exit even if the caller's own error
  handling is silent, and `on_block=webhook_on_block(url)` fires an out-of-band alert the instant a call
  is blocked. A blocked call keeps a redacted excerpt of its command, so `agent-eval {claude,opencode}
  violations` (with no query — 1.1.0 — browses recent history; a keyword narrows it) /
  `blocked-detail <task_id>` (and the `list_violations` / `show_violation` MCP tools) surface *what* was
  blocked; `doctor` now also reports the audit DB's row count proactively, and the HTML report shows
  blocked attempts directly (`insights.blocked_attempts_audit`) even though they never move Gate B/E
  scores. →
  [`Docs/06_LIVEGUARDRAIL.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/06_LIVEGUARDRAIL.md) ·
  [`Docs/07_CLAUDE_CODE_HOOKS.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/07_CLAUDE_CODE_HOOKS.md) ·
  [`Docs/08_AOO_STACK.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/08_AOO_STACK.md) ·
  [`Docs/09_OPENCODE_VS_CLAUDE_CODE.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/09_OPENCODE_VS_CLAUDE_CODE.md)
- **Production output evaluation** (1.3–1.5, opt-in) — score each AI output as it is produced:
  `output_checks=True` checks it was really delivered and that figures, quotes, terms and sensitive data
  match the evidence; `with_subject` judges it against the real request and acceptance criteria (an
  unknown request is *not measured*, never guessed); `with_latency_baseline` compares latency with the
  same work's history; `code_outcome` says whether a code change was tested and passed;
  `evaluation_record` keeps why a verdict was given; `calibrate_by_group` / `recommend_thresholds`
  compare the bars with people's decisions; `judge_select="risk"` spends LLM judging on flagged outputs;
  the single-output report comes as HTML, JSON or an embeddable fragment, in English or Korean.
  → [`Docs/03_INTEGRATION_GUIDE.md` §15](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/03_INTEGRATION_GUIDE.md#15-evaluating-production-outputs-host-integration-v122) ·
  [`Docs/14_API_REFERENCE.md` §17](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/14_API_REFERENCE.md#17-production-output-evaluation-v13v15)
- **Dashboard** — `agent-eval dashboard` (FastAPI): Harness Gate breakdown, File Compare with pairwise
  LLM Judge, anomaly/cost tracking, and a 🔧 Improve tab surfacing the RCA engine.
- **Harness Autopilot** — `agent-eval autopilot` is an optional governance layer on top of this SDK's
  own Gate/decision data: a multi-task/team registry, a human-in-the-loop approval queue (with dual
  sign-off for high-stakes kinds), and a phase gate that can require a human approval, a passing
  Harness Gate verdict, or both, before a task advances — plus its own local dashboard (port 8766).
  → [`Docs/15_AUTOPILOT.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/15_AUTOPILOT.md)

---

## Positioning & Direction

### Where it fits

Agent-Evaluator is a **deployment-readiness judge and iteration harness** — not a tracing platform, and
not a metric library:

| Layer | Representative tools | Question they answer | Relation |
|-------|--------------------|--------------------|----------|
| Tracing / observability | LangSmith · Arize Phoenix · Langfuse | *What happened in this run?* | Consumes it — ships an OTEL exporter + a Phoenix monitor; not a competitor |
| Metric libraries | DeepEval · Ragas · promptfoo | *What's the score on metric X?* | Plugs them in as adapters; the 25 native trackers mean a base install needs none |
| **Readiness + iteration** | **Agent-Evaluator** | ***Is this ready to ship — and if not, what is the smallest set of fixes, in what order?*** | This layer |

Its center of gravity is where the ship / no-ship decision is made: the **CI/CD gate** and the
**analysis → design → development → verification** loop before it. Streaming + OTEL cover production, but
that is not the focus.

### What makes it different

- **Seven non-redundant Gates, not one score.** Goal, behavior, reliability, performance, security,
  multi-agent coordination, observability — each graded pass / warn / fail. "83% accuracy" cannot hide a
  security regression, because they are scored separately.
- **A verdict *and a path*, not just numbers.** Every report and `insights` object leads with
  ship / hold / not-ready + a HIGH/MEDIUM/LOW confidence badge, then an impact-ordered **Path to Green**
  with paste-ready `@agent_eval` snippets — the *smallest* next step, not a dashboard to interpret.
- **Two closed loops, deliberately separated.** A real-time guardrail *blocks* a dangerous tool call
  before it runs (Gate B/E); a batch pass *grades* after. Different code, different timing — the
  guardrail never scores and the scorer never blocks (`FaultInjectionConfig`, `--hold-on-undecided`,
  everything respects that line).
- **Statistical honesty over a confident number.** Wilson CI on the pass-rate; `decision_ready` →
  **exit 75** ("hold for human") when the verdict is borderline; always-valid A/B inference (safe under
  repeated peeking); K-run verdict-stability; Benjamini–Hochberg correction across slices. It declines
  to over-claim on n = 12.
- **Human-on-the-loop by construction.** RCA emits candidates + evidence, never a verdict.
  `improve apply-verify` runs the apply in a throw-away `git worktree` and **never merges or commits**.
  A deploy-decision ledger records who accepted / held / overrode each gate run, and why.
- **Non-invasive and framework-agnostic.** One decorator; your function's signature, return value, and
  exceptions are untouched. 24 framework adapters by pure duck typing — agent-evaluator never imports
  the framework itself.
- **A local-first option.** The **AOO** stack (Agent-Evaluator + Ollama + OpenCode) runs the entire
  loop with no cloud model and no token bill; **AC** (Agent-Evaluator + Claude Code) targets cloud
  models. Same verdict engine, different process model.
- **Backed by a written methodology.** *Harness Methodology* (a companion book) states the discipline —
  *decision before code · prove, don't pass · block ≠ score · don't rebuild what already exists · size
  the model to the task · the human stays accountable* — and this SDK is one reference implementation
  of it.

### Direction

The trajectory from 1.0.0 has moved from **"score the agent"** toward **"drive the whole
build-and-improve loop, with the human's judgment on record"** — toward making the real-time guardrail
trustworthy even with no host process watching it, and, most recently, toward governing the team
workflow around the verdict:

- **1.0.0** — the machine-readable `insights` layer + the `target` / `benchmark` / `experiment` /
  `improve` CLI loop.
- **1.0.5** — *Harness Methodology alignment* (`--hold-on-undecided`, `human_only_patterns`,
  verdict-stability), a *development-support framework* (requirement → golden-case coverage, a
  deploy-decision ledger, thin fault injection, a production → golden candidate queue,
  `improve apply-verify`), and the **HTML report re-cast as a methodology instrument** — three tiers
  (judgment / iteration / evidence), a lifecycle-phase read, and `--html-summary` for a PR body.
- **1.1.0** — *`LiveGuardrail` discovery/durability hardening*: a blocked call is durable and
  discoverable by default now, even for a host-less custom agent loop with no Claude Code/OpenCode
  bridge and no visible message (`tool_guard(audit_blocked=True)` default, `audit_log_path=` crash-safe
  flush, `on_block=webhook_on_block(...)` out-of-band alert) — plus keyword-free `violations`/
  `list_violations` browsing and an HTML report section for everyone, since a blocked attempt never
  moves Gate B/E scores and a clean scorecard alone would hide it.
- **1.1.1** — *Harness Autopilot* (`agent-eval autopilot`): a HITL approval queue, a task/team registry
  and phase gates that can require a human sign-off, a passing Gate A–G verdict, or both — layered on
  this SDK's own Gate / decision-ledger / claims data, with its own local dashboard. Governance, not new
  scoring.

**Explicit non-goals** — the boundary is a deliberate design choice, not a missing feature: it does not
author or parse specs (EARS), does not provide a sandbox (E2B / Firecracker — that is the team's
infrastructure), does not enforce which model tier a task runs on (that is the runtime's), and never
auto-merges or auto-deploys.

---

## Installation

Extras are organized into **5 categories by intent** — pick the one(s) that match what you're trying
to do. Every category is additive and independent; combine as needed.

| # | Category | Install | What it adds |
|---|----------|---------|---------------|
| **1** | **Base measurement + diagnosis** | `pip install agent-evaluator` | 25 trackers · 33 Harness Config · 7 Gates · LLMJudge · **RCA diagnosis engine** (`agent_evaluator.rca`/`ontology`, no extra deps needed) · full CLI (`gate`/`decisions`/`diagnose`/`abtest`/`trend`/`dataset`/`feedback`/`experiment`/`target`/`benchmark`/`improve`/`claims`/`autopilot`) |
| **2** | **SDK — dashboard + monitoring** | `pip install "agent-evaluator[sdk]"` | FastAPI dashboard (`serve`), Phoenix/OTEL (`otel`), Korean RAG PDF processing (`pdf`+`korean`) — recommended for most users |
| **3** | **Real-time guardrail — OpenCode/Claude Code + MCP** | `pip install "agent-evaluator[mcp]"` | `list_violations` + `search_violations` + `show_violation`, `recommend_fix`, and `ask_insights` stdio MCP servers so OpenCode, Claude Code (or another MCP client) can call them as tools during a live session — the underlying functions already work without this (`recommend_fix`'s knowledge is used directly by `agent-eval diagnose`); this only wires up the MCP protocol layer |
| **4** | **Your agent's framework** | `pip install "agent-evaluator[langchain]"` (or `[crewai]`/`[autogen]`/`[dspy]`/`[pydanticai]`/`[eval]`) | Packages your *agent code* imports directly — agent-evaluator itself works without them via duck typing; install only what you actually use |
| **5** | **Examples / full / dev** | `pip install "agent-evaluator[examples]"` | Everything needed to run `Evaluator_Examples/` with real (non-mock) DeepEval/Ragas/dashboard/Phoenix output. `[full]` = category 4's frameworks all at once (⚠️ 10+ min install); `[dev]` = contributor tooling |

Single-feature extras that don't fit the 5 categories above: `[export]` (dashboard Parquet/Excel),
`[wandb]`, `[mlflow]`, `[semantic]` (`sentence-transformers`, for `PerformanceMonitor(use_semantic_hallucination=True)`),
`[e2e]` (`playwright`, for `browser_execution.py`'s headless-Chromium rendering check — opt-in only,
run `python -m playwright install chromium` after installing). Full package-by-package breakdown: [`pyproject.toml`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/pyproject.toml).

---

## CLI Commands

| Command | Description |
|---------|-------------|
| `agent-eval init` / `check` | Interactive API key setup / configuration status |
| `agent-eval dashboard [dir]` | FastAPI dashboard web server |
| `agent-eval gate <result.json>` | CI/CD quality gating (`--require-spec-coverage` exit 4 · `--hold-on-undecided` exit 75 · `--decision-log` · `--html-out`/`--html-summary`/`--locale ko` · `--provider`/`--pipeline-template-id` scoped targets) |
| `agent-eval decisions list\|record` | Deploy-decision ledger — record who accepted / held / overrode / rejected a gate run, and why |
| `agent-eval diagnose <result.json>` | Root-cause diagnosis for a Gate regression |
| `agent-eval abtest <files...>` | Statistical A/B / N-way comparison |
| `agent-eval trend <dir>` | Regression detection across sequential results |
| `agent-eval dataset build\|promote\|health\|review-candidates` | Golden-dataset extraction / HITL promotion / coverage health / production-candidate review queue |
| `agent-eval feedback export-preferences` | Export A/B preference rows (pairwise-judge / annotation / contrast-pair) to JSONL — export only |
| `agent-eval status [--root DIR] [--json]` | One-screen summary of `.aoo/{targets,reference,decisions,experiments,claims}` — start here before the commands below |
| `agent-eval target set\|show\|clear` | Pin project SLOs (`.aoo/targets.json`), optionally scoped `--provider`/`--pipeline-template-id` — used by `gate` and the report's "below target" lines |
| `agent-eval benchmark set\|show\|clear` | Pin an external reference distribution (`.aoo/reference.json`) for percentile + gap-to-frontier |
| `agent-eval experiment register\|list\|score` | Register a Gate/field hypothesis, score predicted vs actual |
| `agent-eval improve plan\|start\|verify\|patch\|apply-verify` | Closed loop: proposal → experiment → re-verify → outcome log (`apply-verify` applies in an isolated `git worktree`, never merges) |
| `agent-eval monitor` | Arize Phoenix + OTEL real-time monitoring |
| `agent-eval opencode` / `claude` `install\|upgrade\|doctor\|test-config\|uninstall` | Install & manage the LiveGuardrail OpenCode plugin / Claude Code CLI hooks (`test-config` asserts the resolved guardrail config against a case file) |
| `agent-eval opencode` / `claude` `violations\|blocked-detail` | Search (or, with no query, browse most-recent-first) past Gate B/E blocks; show the exact blocked command for a session |
| `agent-eval claims add\|list\|release\|audit\|enable-live-check` | Team scope-claim management (`.aoo/claims.jsonl`); `enable-live-check` wires claims into a LiveGuardrail config |
| `agent-eval autopilot install\|dashboard\|new-task\|...` | Harness Autopilot — an HITL approval queue, task/team registry, and phase-gate governance layer on top of this SDK's own Gate/decision data, with a local dashboard (port 8766) |

---

## Examples

33 standalone, book-chapter-based files in [`Evaluator_Examples/`](https://github.com/bullpeng72/Agent-Evaluator/tree/HEAD/Evaluator_Examples/) (`ch01`–`ch33`),
covering everything from a first evaluation to the full RCA/A/B-testing improvement loop and checking one production
output (`ch33` — output checks, evidence grounding, sensitive data, Korean report, independent judge):

```bash
pip install "agent-evaluator[examples]"
cd Evaluator_Examples && python ch01_first_eval.py   # ... through ch33_production_output_checks.py
```

---

## Project Structure

```
agent_evaluator/
├── decorators.py     # agent_eval · batch_eval · conversation_eval · QuickEval facade (quick_eval.py)
├── gates/            # Gate A–G scoring (gate_a_goal/ … gate_g_observability/) + LiveGuardrail
├── core/trackers/    # 25 Native Trackers (Layer 1 foundation · Layer 2 agentic/security) + monitor.py
├── rca/              # diagnose() — Gate-regression root-cause diagnosis + improvement/experiment logs
├── ontology/         # GATE_GUIDANCE · NATIVE_METRIC_RULES · MAST + single-agent failure taxonomies
├── reporting/        # insights.py (build_insights) + comprehensive_report.py (self-contained HTML)
├── integrations/     # LLMJudge · DeepEval/Ragas adapters · MCP servers · live-guardrail bridges
├── serve/            # FastAPI dashboard ([sdk] extra)
└── cli/              # agent-eval CLI (init, check, dashboard, gate, decisions, diagnose, abtest, trend, dataset,
                      #   feedback, experiment, target, benchmark, improve, claims, autopilot, monitor,
                      #   opencode, claude)

Evaluator_Examples/   # 33 example files (ch01–ch33)
tests/                # 6,011+ test functions
```

---

## Changelog

- **v1.5.5** (2026-12-26) — Fix: `term_consistency` no longer flags 법리/법률 (distinct real legal terms) as a typo.
- **v1.5.4** (2026-12-26) — Fix: `term_consistency` no longer flags ordinary unrelated Korean word pairs (들어/만들어) as a typo.
- **v1.5.3** (2026-12-24) — Gate E/G false-positive fixes (test-placeholder passwords, honest no-evidence citations) and SPEC-047's orphaned Korean-OOV check finally wired into the pipeline.
- **v1.5.2** (2026-12-22) — Trajectory step judging, a live response-content guardrail, adversarial tool-response injection, a multi-turn user simulator, and gate trust/Korean OOV/output-verification checks; fix: a failed LLM Judge call no longer wipes out every Gate A–G score; fix: the HTML report now renders trajectory judging, shared-cause RCA, and the baseline diff (previously computed but never shown).
- **v1.5.1** (2026-12-21) — Per-provider/pipeline target overrides in `.aoo/targets.json`; a `--locale` flag for `agent-eval gate --html-out`; `agent-eval status`; NO_COLOR support; fix: a blocked network no longer breaks token estimation.
- **v1.5.0** (2026-12-09) — Judge against the real request and acceptance criteria; latency vs. history; did the code change work; calibration advice from people's verdicts; risk-first LLM judging; full Korean report.
- **v1.4.1** (2026-12-09) — Fix: one Korean tokenizer per process (10x faster); registry safe under concurrent writers.
- **v1.4.0** (2026-12-09) — Sensitive-data checks in Gate E; single-output report as JSON / fragment / Korean; independent judge model.
- **v1.3.4** (2026-12-08) — Fix: verified failures now count as incomplete in TCR and Gate C; no more term-check false alarms on everyday words.
- **v1.3.3** (2026-12-08) — One rule and wording for stored checks (`check_status`, `check_findings`); output checks in the stored shape; repeated-failure count.
- **v1.3.2** (2026-12-08) — `grounding` (figures, quotes, terms vs. evidence); host checks in the same findings list; reason codes; profile aliases; pipeline verdicts.
- **v1.3.1** (2026-12-08) — Warning accuracy vs. people's decisions; agent scorecards; self-judging warning; leaner single-output report.
- **v1.3.0** (2026-12-08) — `output_checks=True`: undelivered outputs are verified failures, slide/line/table checks, "What to check" findings, `deck` profile.
- **v1.2.2** (2026-12-08) — Official host hooks (`pre_record`, `task_transforms`); unknown prices never guessed; report `targets=` / `mode="single"`.
- **v1.2.1** (2026-12-07) — Fix: the LLM judge's explainability score now reaches Gate G.
- **v1.2.0** (2026-12-07) — Verified-outcome TCR, measurement states, LLM judge on any server, SLA classes, evaluation profiles, Gate calibration.
- **v1.1.3** (2026-12-03) — Gate failures surfaced; HTML scored on visible text; Korean-aware Gate A completeness.
- **v1.1.2** (2026-11-25) — Dashboard fix for current FastAPI; Korean reasoning markers for Gate G.
- **v1.1.1** (2026-09-23) — `agent-eval autopilot`: approval queue, team registry, dashboard; skills ship as package data.
- **v1.1.0** (2026-09-11) — LiveGuardrail: blocked attempts audited by default, block alerts, violation browsing.
- **v1.0.6** (2026-09-10) — `decorators.py` split (no API change); `--help` lists all subcommands.
- **v1.0.5** (2026-09-09) — Harness Methodology alignment; 3-tier HTML report; opt-in CI gating options.
- **v1.0.4** (2026-09-08) — Blocked calls keep a redacted excerpt; `show_violation` MCP tool.
- **v1.0.3** (2026-09-08) — Fix: `search_violations` MCP reads the Claude Code DB.
- **v1.0.2** (2026-09-04) — Phoenix/OTEL annotations and pinning.
- **v1.0.1** (2026-09-03) — Report generation hardening; dashboard/report parity.
- **v1.0.0** (2026-08-31) — General availability: machine-readable `insights` and the improve CLI loop.

Full history (incl. the `1.0.0-rc.1`–`rc4` series): [`CHANGELOG.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/CHANGELOG.md).

---

## Documentation

| | |
|---|---|
| [`Docs/01_GETTING_STARTED.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/01_GETTING_STARTED.md) | Decorators, QuickEval, first evaluation |
| [`Docs/02_METRICS_GUIDE.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/02_METRICS_GUIDE.md) | All 58 metrics — formulas, activation conditions |
| [`Docs/03_INTEGRATION_GUIDE.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/03_INTEGRATION_GUIDE.md) | 24 framework adapters, auto-detection |
| [`Docs/04_DATA_GUIDE.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/04_DATA_GUIDE.md) | Golden datasets, evaluation data design |
| [`Docs/05_QUALITY_GATE.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/05_QUALITY_GATE.md) | Harness Gates, CI/CD gating, RCA diagnosis |
| [`Docs/06_LIVEGUARDRAIL.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/06_LIVEGUARDRAIL.md) | `LiveGuardrail` subsystem reference — all usage modes + v1.1.0 discovery/durability hardening |
| [`Docs/07_CLAUDE_CODE_HOOKS.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/07_CLAUDE_CODE_HOOKS.md) | **AC stack** (Agent-Evaluator + Claude Code) — the same guardrail via native Claude Code CLI hooks |
| [`Docs/08_AOO_STACK.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/08_AOO_STACK.md) | **AOO stack** (Agent-Evaluator + Ollama + OpenCode) — the fully-local real-time-guardrail reference integration |
| [`Docs/09_OPENCODE_VS_CLAUDE_CODE.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/09_OPENCODE_VS_CLAUDE_CODE.md) | AOO vs AC — detailed side-by-side comparison |
| [`Docs/10_OBSERVABILITY.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/10_OBSERVABILITY.md) | Dashboard, alerts, anomaly detection |
| [`Docs/11_OTEL_DATA_REFERENCE.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/11_OTEL_DATA_REFERENCE.md) | Every span, attribute, metric & Phoenix annotation sent over OpenTelemetry |
| [`Docs/12_OPERATIONS.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/12_OPERATIONS.md) | Install variants, Docker, per-environment config, performance tuning, troubleshooting |
| [`Docs/13_OUTPUTS.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/13_OUTPUTS.md) | Result JSON · HTML reports · CLI · dashboard · AI-runtime output system |
| [`Docs/14_API_REFERENCE.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/14_API_REFERENCE.md) | Full public API reference |
| [`Docs/15_AUTOPILOT.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/Docs/15_AUTOPILOT.md) | Harness Autopilot — HITL approval queue, task/team registry, phase gates, dashboard |
| [`CHANGELOG.md`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/CHANGELOG.md) | Version history |

Also available in-app once the dashboard is running: `agent-eval dashboard` → **SDK Reference**
(`/sdk-docs`) and **REST API** (`/api/docs`).

---

## Development

```bash
git clone https://github.com/bullpeng72/Agent-Evaluator.git
cd Agent-Evaluator
pip install -e ".[dev]"

pytest                          # run tests
ruff check agent_evaluator/    # lint
mypy agent_evaluator/          # type check
```

## License

MIT — see [`LICENSE`](https://github.com/bullpeng72/Agent-Evaluator/blob/HEAD/LICENSE).
