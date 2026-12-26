# Changelog

## v1.5.5 (2026-12-26) — term_consistency false positive on 법리/법률 (distinct legal terms)

- 🐛 The same HAIR-Platform contract-review pipeline had `term_consistency` flag "법리" as a
  typo of "법률" and tell the agent to unify them — same length, same leading consonant (ㄹ),
  but two distinct real legal terms (법리 = legal reasoning/principle, 법률 = statute/law
  itself), like the existing 반사/발사 case. Both added to `_COMMON_TERMS` in `grounding.py` so
  neither is treated as a broken fragment of the other.

## v1.5.4 (2026-12-26) — term_consistency false positive on ordinary Korean word pairs

- 🐛 A HAIR-Platform production pipeline (contract review stage) had `term_consistency` flag
  "들어" as a typo of "만들어" and tell the agent to "unify" them — both are ordinary, unrelated
  Korean words that happen to share the character-level "drop one syllable" pattern the rule
  looks for. `_PREFIXES` in `grounding.py` gains 만, accepting the same false-negative trade-off
  the rest of that set already makes (지정/미지정, 실행/재실행, etc.).

## v1.5.3 (2026-12-24) — Gate E/G false-positive fixes and a Korean OOV check nobody had wired up, all from one real evaluation run

Three SPEC commits (054–056), all from one HAIR-Platform real-world evaluation run surfacing
false positives/negatives in Gate E and Gate G.

- 🐛 **SPEC-054** Gate E flagged tutorial/test placeholder credentials (`password = "password123"`)
  as a critical secret leak, identically to a real one. `grounding.is_placeholder_secret()` (new)
  filters known placeholder literals out of `OutputLeakageDetector`'s password check; a real-looking
  password is still caught. `gate_e_security` details also gain `avg_leakage_confidence` (reference
  only — the per-task `confidence` `detect_leakage()` already computed was never read anywhere).
- ✨ **SPEC-055** wires `korean_lexicon.lexicon_advisory()` (SPEC-047) into
  `check_output()`/`_stored_checks()`/`output_findings()` — it was a fully-built, fully-tested
  function nobody ever called. Catches a Korean word invented/garbled consistently throughout a
  document (e.g. "재택근무" → "재근근무" everywhere), which `grounding.term_consistency()` cannot —
  that check only flags a word that differs from the evidence or from elsewhere in the same
  document, so a uniform typo has no contrast to catch it by. Advisory only, verified to never feed
  any Gate's aggregation source.
- 🐛 **SPEC-056** Gate G's citation check scored an honest "I could not find evidence for this"
  response as `missing_citations`, identically to a response that had evidence and just forgot to
  cite it. `ExplainabilityConfig.no_evidence_markers` (new, populated by default) exempts the
  citations check into "not measured" (same shape as `require_citations=False` — the key is simply
  absent from `checks`, so it does not count against the score) when the response says so honestly.

## v1.5.2 (2026-12-22) — trajectory judging, adversarial injection, a live response guardrail, and a report-quality audit

Four SPEC commits in one day (046–053) ported field-tested checks from a downstream platform's own
dogfooding, followed by an audit of the HTML report itself against its own insight layer — catching
insight sections that were computed but silently never rendered.

- ✨ **SPEC-046** `gate_calibration.gate_trust()` — flags which Gates' kappa-vs-human agreement is strong
  enough (sample count + kappa bar) to use as evidence, vs. excluded/untested.
- ✨ **SPEC-047** `korean_lexicon.py` — advisory Korean OOV (invented-word) detection via kiwipiepy,
  alongside the existing `grounding.py` term-consistency check.
- ✨ **SPEC-048** `code_execution.py` / `browser_execution.py` — actually run a deliverable's embedded
  Python/JS tests and open its HTML in headless Chromium, instead of only checking that they parse.
  Isolation-first: nothing executes without Docker or an explicit opt-in
  (`AGENT_EVALUATOR_ALLOW_LOCAL_CODE_EXEC`); new `[e2e]` extra for Playwright.
- ✨ **SPEC-049** `user_simulator.py` — a synthetic multi-turn conversation simulator driving
  `ConversationSession` scoring unchanged.
- ✨ **SPEC-050** a new ontology module classifies existing Gate E security findings into 5 injection
  vectors (prompt/tool/skill/environment injection + privacy leakage), wired into `insights.py` only.
- ✨ **SPEC-051** `gates/adversarial_injection.py` — a `fault_injection` sibling that tampers a successful
  tool result (append/replace, caller-supplied payloads, `target_tools` scoping), wired through
  `tool_guard()`/`@agent_eval(adversarial_injection=...)`.
- 🐛 **The async `@agent_eval` wrapper never called `_exit_fault_injection()`** in its `finally` block
  (the sync wrapper did), leaking the fault-injection contextvar across async calls.
- ✨ **SPEC-052** `LLMJudge.judge_trajectory()` (Agent-as-a-Judge) — judges a full tool-call trajectory +
  final response in one LLM call; surfaced via the opt-in `insights.trajectory_judgment` section.
- ✨ **SPEC-053** `LiveGuardrail.check_response()` — a live response-content guardrail that blocks or
  redacts an agent's final response text, reusing `OutputLeakageDetector`'s own compiled patterns (no new
  pattern tables, no LLM call); wired into the decorator's new `response_guard` parameter.
- 🐛 **Four report-quality fixes found by auditing `comprehensive_report.py` against `insights.py`**:
  `insights.trajectory_judgment` had zero HTML render (a new "Trajectory Judgment" card); the generalized
  RCA `shared_cause_explanations`/`independently_investigate_gates` had zero render (only the old
  SLA-only backward-compat field was shown); the HTML report's CI badge (`_metric_ci_data`) was a second,
  independent reimplementation of `insights._metric_confidence_section`'s bootstrap-CI logic, now a thin
  adapter over the one computation; `experiment_metadata` (the baseline-to-current git diff) was computed
  but no caller anywhere ever opted into `with_experiment_metadata=True` — `_build_diagnosis` now does, and
  renders the commit range, diff-stat, changed files and commits-between.
- 🐛 **The `full` install extra was missing `kiwipiepy`** (needed by the new SPEC-047 OOV check); the
  `[llm]` extra (openai/anthropic have been core dependencies for a while) is now a documented no-op kept
  only for backward compatibility, instead of 5 stale `pip install agent-evaluator[llm]` hints across the
  CLI, docstrings and examples.
- 🐛 **A failed LLM Judge call (bad/expired API key, network error, timeout) could silently wipe out every
  Gate A–G score for the whole report**, not just the judge-based faithfulness signal. The error path
  returns a per-task judge result shaped `{"skipped": False, "scores": None, ...}`, and
  `.get("scores", {}).get("faithfulness")` only substitutes its default when the key is *absent* — not
  when it is present and `None` — so the next `.get()` raised `AttributeError: 'NoneType' object has no
  attribute 'get'` inside `harness_groups` aggregation (`gates/shared_metrics.py`,
  `gates/gate_c_reliability/aggregate.py`) and the whole computation was swallowed into "Gate A-G scores
  are missing from this report." Found by running all 33 `Evaluator_Examples/` end to end with an expired
  key. Fixed by falling back to `{}` when the key's *value* is `None`, not just when it is missing; a
  failed judge call on one task now simply drops that task's faithfulness signal instead of taking down
  every other Gate's score.
- ✅ 68 + 23 + 18 + 1 + 44 + 16 + 1 = 171 new tests across the six fixes; 6169 passed overall, 0 regressions.

## v1.5.1 (2026-12-21) — a scoped target override, a Korean CLI report, and a hardened token estimator

Found while reviewing a downstream platform's real usage of this SDK: a mixed-provider deployment needing
a looser Gate D bar for a local model than a cloud one, a closed network breaking token counting outright,
and no way to get a Korean HTML report without calling the Python API directly.

- ✨ **Scoped target overrides** — `.aoo/targets.json` gains `overrides[]`: each entry patches the bar for one
  `provider` or `pipeline_template_id` (`gates` deep-merged, everything else replaces).
  `utils.targets.resolve_targets(targets, provider=, pipeline_template_id=)` flattens one run's effective
  targets (base < provider < pipeline) into the same shape every existing reader already expected — no
  other code needed to change. `agent-eval target set/show/clear --provider|--pipeline-template-id` and
  `agent-eval gate --provider|--pipeline-template-id` wire it into the CLI.
- 🐛 **A per-gate threshold of exactly `0.0` ("don't enforce this gate") was silently dropped** — the
  existing range check (`0.0 < v <= 1.0`) treated it as unset rather than a deliberately permissive bar.
- 🐛 **`estimate_tokens()` only caught `ImportError`** — on a closed network, tiktoken is importable but
  raises on first use of an encoding (it fetches and caches its BPE rank table over HTTP), and that
  exception propagated out of `TaskResult` creation itself instead of falling back to the heuristic.
- ✨ **`agent-eval gate --html-out --locale {en,ko}`** — the CLI's HTML-report path
  (`generate_html_from_result_file`) gets the same `locale=` option `generate_comprehensive_html_report`
  already had; default stays English.
- ✨ **`agent-eval status`** — one screen folding `.aoo/{targets,reference,decisions,experiments,claims}`
  into a summary via each command group's own loader. **NO_COLOR** (https://no-color.org) now disables
  ANSI color across the whole CLI, not just the handful of files that already checked it.
- 🐛 **`findings.check_texts`/`check_findings`/`reason_text` defaulted to Korean**, inconsistent with the
  rest of the module's English-default convention — fixed, with `--hold-on-undecided`'s exit-75 CI
  guidance clarified alongside it.
- 🔧 Cross-links between the eval-results dashboard (8765) and the Autopilot board (8766); the top-level
  `--help` regrouped by role instead of one flat list.
- ✅ 13 new tests.

## v1.5.0 (2026-12-09) — judge against the real request and its criteria, latency against history, did the code work, calibrate with people

Measured on a production Korean work platform's pipeline (5 outputs): Gate A failed 4 of 5 and a good 15,000-character design document was scored "off topic" because a pipeline stage passed its role name as the request; Gate D was 0 for 4 of 5 (a fixed 10-minute target against 10–20 minute local-model stages); all 7 "term differs" warnings were false; and nobody could tell afterwards why a verdict was given.

- ✨ **`task_transforms.with_subject(task, request=, criteria=, evidence=, kind=)`** — say what an output is judged against in one place. `request=None` means *unknown*: no "off topic" failure, no request keywords as expected elements, and Gate A is not measured (`reason_code "no_request"`) unless a ground truth or expected elements are given. Without the call nothing changes.
- ✨ **`task_transforms.with_latency_baseline(task, history_seconds, factor=2.0, min_samples=3)`** — grade latency against this work's own recent durations: 1.0 up to the median, 0 at `factor` × median. Too little history → latency is not checked; when no task has a baseline, Gate D is not measured (`reason_code "no_baseline"`).
- ✨ **`findings.evaluation_record(harness_groups, tasks)`** — what to store next to the scores: SDK / scoring version, profile, whether the request was known and an excerpt, criteria, kind, output failure, Gates not measured with reason codes, the judge that actually scored, output model, latency baseline.
- 🐛 **Term check false alarms** — Korean prefix / suffix derivations (지정↔미지정, 실행↔재실행, 독립↔독립적, 실행↔실행되) and verb forms (분해↔분리해) are related words, not slips; a two-syllable particle now comes off a one-syllable noun ("값으로" → "값"). Six of the seven production false alarms are gone; real slips (1분기→1분, 발표→발포, 인건비→건비) are still caught. Two real words one syllable apart (반사↔발사) still can be flagged.
- ✨ **Acceptance criteria — `agent_evaluator.criteria`** — `extract_criteria(text)` pulls requirement items from a requirements document (`SPEC-001`, `REQ-2`, `R3.`, table rows with such ids, lists under a requirements heading); `check_criteria(output, criteria, kind=)` marks each `met` (its id is named — ranges like `SPEC-001~026` count — or most of its content words are in the output), `not_met`, or `unknown` (code outputs only count id references). Requirement boilerplate (EARS "WHEN … THE SYSTEM SHALL") is ignored and Korean endings are stripped. Criteria given to `with_subject` become the advisory stored check `acceptance_criteria` and the finding "다루지 않은 받아들일 조건(요구사항)". On a production pipeline's 26 requirements it found the design, plan and code covered all of them and the code review missed one.
- ✨ **The declared kind picks the profile** — `with_subject(kind=)` (`code`, `diff`, `deck`, `table`, `message`, `document`, `email`, `text`, `review`) chooses the built-in profile under `profile="auto"`; evidence alone no longer makes every output "rag". Multi-agent runs still take the multi-agent profile.
- ✨ **Did the code change work? — `agent_evaluator.code_outcome`** — `parse_test_output` reads pytest, unittest, Jest, Vitest, `node --test`, Go, Cargo and Maven / Gradle summaries; `is_test_command` spots test runs; `code_outcome` / `session_outcome` give the stored check `code_outcome`: `fail` when the last run had failures, `warn` when files were edited after it or changed with no test run, with Korean reasons and the finding "코드 변경이 테스트로 확인되지 않았습니다".
- ✨ **Claude Code and OpenCode sessions report the code outcome** — LiveGuardrail's session snapshot (`to_task_extra`) now carries `code_outcome` from the session's own edits and test commands, so both integrations save it in the session report without plugin changes; the Claude Code session summary adds a line ("code: 3 file(s) changed, last tests 12/14 passed, 1 file edit(s) after the last test run"). Long tool outputs keep their last 2,000 characters (`stdout_tail`), where test summaries are.
- ✨ **Calibrate by slice — `gate_calibration.calibrate_by_group` / `recommend_thresholds`** — `GateLabel` takes an optional `group` (a pipeline, a profile) and `source` (approval, edit, feedback, code_outcome …); calibration runs overall and per group and counts sources; `recommend_thresholds(report, current)` says `change` only with enough judged outputs and a real gain in agreement with people (else `keep` / `too_few`) and never applies anything.
- ✨ **Judge where it matters — `PerformanceMonitor(judge_select="risk")`** — outputs the rule checks flagged (unsupported figures / quotes / terms, unaddressed criteria, a format mismatch) or that the host marked with `task_transforms.with_judge_priority` are always judged; the rest at `judge_sample_rate`. The daily budget still applies (`LLMJudge.judge(force=True)`).
- ✨ **The host's own guardrails in Gate E — `task_transforms.with_host_security`** — a host passes what its policy stopped during the run (a write tool after reading external data, a tool needing a person); each blocked attempt halves the task's Gate E component. Tool calls, external reads and masked personal data are recorded as context, not penalties.
- 🌐 **More of the Korean report** — with `locale="ko"` the comprehensive report's headings, Gate names, table headers, status words and summary sentences are Korean too (`reporting.report_ko.localize`, text nodes only). The "next actions" advice is Korean too (`metric_registry.COMPONENT_GUIDANCE_KO`, `component_guidance_for(field, locale="ko")`). Formulas, config keys, ids, model names and versions stay as written.
- ✨ **OpenCode session summary says whether the code change worked** — the same `code:` line as the Claude Code SessionEnd summary (files changed, last test result, untested edits); written to the session when the code outcome changes (a failure, untested edits, or a recovery), not only when violations grow.
- 🔧 **No side effects** — production-style evaluation (record, report data, Korean HTML report, decorator) writes no files (now a test). `AGENT_EVALUATOR_REGISTRY=off` stops `save_to_file` from registering in `~/.agent_evaluator` (servers, CI, sandboxes).
- ✅ 63 new tests.

## v1.4.1 (2026-12-09) — one Korean tokenizer per process; a registry that survives concurrent writers

Found by running every book example (`Evaluator_Examples/ch01`–`ch32`) side by side.

- 🐛 **Korean tokenizer built over and over** — every evaluator with `use_korean_tokenizer=True` (and Gate A's context-retention check) built its own `kiwipiepy.Kiwi`: ~0.6 s and every CPU core each time, and each new instance's first analyses were slow. One example run built 46 (59 s; 4 examples at once took 10 minutes and more). One shared instance per process now (`ch01` 59 s → 5 s).
- 🐛 **Data registry corrupted by concurrent writers** — `~/.agent_evaluator/registry.json` was opened with `'w'` (emptied) *before* the lock was taken, so a parallel reader saw an empty file and two writers interleaved ("Extra data" / "Expecting value"; entries lost). Saves now write a temporary file and swap it in (`os.replace`), and each read-modify-write holds `registry.lock`.
- 🔧 **`ch32_ollama_realtime.py`** — calls Ollama with `"think": false` (a reasoning model took over 10 minutes for a one-line question), picks the smallest chat model when none of the preferred ones is installed, `OLLAMA_MODEL` / `OLLAMA_TIMEOUT` / `OLLAMA_HOST`, and a timeout prints what to do instead of a traceback.
- ✨ **New example `ch33_production_output_checks.py`** — one production output checked end to end: `output_checks`, evidence grounding, sensitive data (Gate E), findings in Korean, `report_data` / `render_fragment` / Korean HTML report, independent judge, `scorecard` and `evaluate_run`. No API keys.
- ✅ 3 new tests.

## v1.4.0 (2026-12-09) — Gate E measures every checked output; single-output report as data, fragment and Korean

A production host showed Gate E as "not measured" for almost every output (the security trackers are opt-in), its reports were English only, and it had to open each report in a new tab.

- ✨ **`grounding.sensitive_data(text, basis=)`** — secrets and personal identifiers in an output (API keys, private keys, `password: …`, JWTs, database URLs with a password, Korean resident registration numbers, Luhn-checked card numbers). Placeholders and values already in the request or evidence are not counted; values are masked. Contact details and file paths are left out on purpose.
- ✨ **`output_checks=True` measures Gate E** — every checked output records `extra["output_leakage"]` from that check (unless a security tracker already did), so Gate E is 1.0 for a clean output and 0 when a secret leaks, instead of "not measured". The stored check `sensitive_data` (kept only when something was found — a clean output's pass is Gate E's) and the finding "The output contains a secret or a personal identifier" (Korean wording included) replace the generic Gate E line.
- ✨ **`reporting.output_report.report_data(monitor, targets=, extra_findings=, locale=)`** — the single-output report as JSON: verdict (`pass` / `check` / `review` / `no_data`), findings, Gates with targets, what was not measured and why, who scored it, and the output's visible text with problem spans (unsupported figures, quotes, terms, sensitive data — masked). **`render_fragment(data)`** — an embeddable HTML fragment (no `<html>`, CSS scoped under `.aer`).
- ✨ **`generate_comprehensive_html_report(..., locale="ko")`** — the single-output parts (verdict, what to check, output preview with marked spans, scorer line) and `<html lang>` in Korean; Gate detail sections stay in English.
- ✨ **Independent judge** — `PerformanceMonitor(judge_independent_model=…)` (`LLMJudge(independent_model=…)`): when a task's output was written by the judge model itself (`extra["output_model"]` or `model_name`), that model scores it instead (`judge_call_fn` receives its name; the result carries `independent_of`). Reports name the model that actually scored, so the "judged its own output" warning no longer fires when the independent judge stepped in.
- ✅ 22 new tests.

## v1.3.4 (2026-12-08) — a verified failure is not complete; everyday period words are not broken terms

Found while re-tuning a production host's evaluation bars on its Korean golden set (15 outputs labelled by people).

- 🐛 **TCR and Gate C counted failed outputs as complete** — since 1.3.0 `output_checks` marks an undelivered result as a verified failure (`success=False`), but TCR and Gate C count `completion_score`, which stayed 1.0: an off-topic, looping or cut-off answer scored Gate C 1.0 and TCR 100%. `task_transforms.with_outcome(success=False)` now also sets `completion_score` to 0 (golden set: Gate C 1.0 for good outputs, 0 for every verified failure).
- 🐛 **Term check false alarms** — `grounding.term_suspects` flagged everyday business words as an evidence term with a syllable lost ("분기" for "전분기", the accounting "전기 대비" for "전분기 대비"). Common period / business words complete on their own are no longer compared; real slips ("1분기" → "1분", "발표" → "발포") are still caught.
- ✅ 2 new tests.

## v1.3.3 (2026-12-08) — one rule and one wording for stored checks

The production host still had four copies of the "is this a finding?" rule (screen, approval helper, report, calibration), a second set of Korean texts, and code that re-derived the SDK's output-check scores into its stored shape. Each now comes from the SDK.

- ✨ **`findings.check_status(check)`** — the state of one stored check (`fail` / `warn` / `ok` / `not_measured`) in the shape hosts keep next to a result (`evaluate_gate_scores` Gates, output checks, host checks).
- ✨ **`findings.check_findings(checks, titles=, helps=, skip=, locale=)`** — the "what to check" items of a stored checks dict with the SDK's wording for its own codes and the host's for theirs; **`findings.check_texts(locale)`** for a UI that renders stored checks itself.
- ✨ **`output_signals.as_checks(signals)`** — the measured output checks (`numeric_grounding`, `quote_grounding`, `term_consistency`, `slide_count`) already in the stored shape; `check_output` keeps them in `extra["output_signals"]["checks"]`.
- ✨ **`scorecard.consecutive_failures(records)`** — how many of the newest runs in a row failed, counting only the newest scoring rules.
- ✅ 3 new tests.

## v1.3.2 (2026-12-08) — no host workarounds left for evidence checks, findings, reasons and profiles

A review of the production host found seven places where it still did the SDK's job. Each now has an SDK API; the host removed its copy.

- ✨ **`agent_evaluator.grounding`** — evidence checks without an LLM, ported from the host: figures (percentages, and amounts in change / comparison sentences, reproduced by one ratio / change rate / difference of evidence numbers), quotations next to a citation marker, terms one syllable off an evidence word, and words a rewrite garbled. `output_checks=True` now uses them: `output_signals.unsupported_figures` (more precise than 1.3.0 — the golden set's `bad_wrong_numbers` is now flagged) plus `quotes` / `terms` in `extra["output_signals"]`.
- ✨ **One "what to check" list** — `output_findings(..., extra=[host findings], locale="ko")` (Korean titles and "what was measured" help) and `generate_comprehensive_html_report(..., extra_findings=[...])`, so a host's own checks (code tests, browser runs) appear next to the SDK's; new finding codes `quotes_unsupported`, `terms_suspect`.
- ✨ **Reason codes** — `measurement.reason_code` (`no_data`, `error`, `single_agent`, `structured_output`, `profile:<name>`, `host`), `set_gate_not_applicable(..., reason_code=)`, `findings.not_measured(hg, locale="ko")` and `findings.reason_text(code, "ko")` — hosts no longer parse English reasons.
- ✨ **`profile_aliases`** — `PerformanceMonitor(profile="auto", profile_aliases={"message": "qa"})` applies host rules to auto detection.
- ✨ **`agent_evaluator.pipeline_runs`** — `stage_pass_ratio(checks, include)`, `StageResult`, `evaluate_run(stages)` (run verdict, first failing stage, reworks).
- ✨ **Gate F for team runs** — `extra["team_run"] = True` with fewer than two agents taking part (even with no hand-off recorded) → not applicable (`single_agent`), not "no data".
- ✨ **`task_transforms.with_run_info` / `sla_class_for_run`** — the latency class from the kind of run (multi-step → long_running, local model → local_model, several calls → multi_call; `plain_class=None` keeps a host's configured SLA).
- ✅ 11 new tests; `harness_groups.schema.json` adds `measurement.reason_code`.

## v1.3.1 (2026-12-08) — learning from people's decisions, agent scorecards, a leaner single-output report

- ✨ **`agent_evaluator.outcomes`** — `finding_accuracy([OutcomeLabel(run_id, human="pass"|"fail", findings=[codes], reason=…)])` compares the "what to check" a person saw with what they decided: **false-warning rate** (approved outputs that carried a warning), **missed-problem rate** (rejected outputs with no warning), kappa, per-code precision and the latest examples. Labels can arrive any time after the evaluation (approval, rejection, edit).
- ✨ **`agent_evaluator.scorecard`** — `scorecard([EvalRecord(...)])` builds an agent / pipeline card from the host's stored evaluations (no result files): Gate averages over measured runs only, pass rate with a 95% Wilson interval, recent-vs-earlier change, and only the newest scoring rules (others counted as `excluded_other_versions`).
- ✨ **Who scored it** — `task_transforms.with_output_model(task, model)`; single-output reports show "Scored by Agent-Evaluator x · scoring rules y · LLM judge z" and warn when the judge model also wrote the output (self-preference).
- 🐛 **Scoring rules are labelled** — with `output_checks=True` the overall `scoring_version` is `"<rules>+output_checks"`, so results scored with and without the checks are never averaged or calibrated together.
- ⚡ **Leaner single-output report** (`mode="single"`, ~51 KB → ~32 KB): eval-set sections (design contract, uncertainty budget, recommendations, diagnosis, conclusion, review queue, efficiency) are left out, Gates that were not measured appear only in the "What to check" card, and a 0.6 KB script (open the section a link points to) replaces the 8.7 KB eval-set script.
- ✅ 13 new tests (`tests/test_v131_outcomes_and_report.py`).

## v1.3.0 (2026-12-08) — production output checks, a "what to check" list and a slide-deck profile

The checks a Korean human/AI work platform ran on its side before handing outputs to the SDK are now part of the SDK, so the host no longer computes completion, visible text, request keywords or slide counts itself. All new behaviour is opt-in; defaults are unchanged.

- ✨ **`PerformanceMonitor(output_checks=True)`** (runs after the `pre_record` hooks; also `task_transforms.check_output` for a hook):
  - an output that is not a delivered result — empty, a generation loop, work notes / thinking aloud instead of the result, HTML cut off before the end, off-topic (none of three or more request keywords), or figures that contradict the evidence (`record_task(context=…)`) — is a **verified Gate A failure** and is scored as no answer;
  - HTML documents *and fragments* (a deck `<main><section>…`) are scored on their visible text;
  - the request's content keywords, without shape words ("10장으로", "HTML", "표로", "3줄"), become the expected elements, and the outcome counts as verified;
  - shape instructions are checked against the structure: slide count (exact), line count (±1, or a section of that many lines such as a "3줄 요약"), table;
  - findings are kept in `task.extra["output_signals"]` (`failure`, `failure_text`, `kind`, `format`, `figures`).
- ✨ **`agent_evaluator.output_signals`** — the pure functions behind it: `failure_reason`, `visible_text`, `is_markup`, `slide_count`, `format_constraints` / `check_format` / `format_words`, `unsupported_figures` (numbers with a unit that are neither in the evidence nor one calculation away; citation markers and dates ignored) and `effective_request` (a short follow-up such as "C-Level 수준, 10장으로 구성" is judged together with the earlier request).
- ✨ **`agent_evaluator.findings`** — `output_findings(harness_groups, tasks, targets)` merges output-check failures, shape mismatches, unsupported figures and Gates below target into one list (`code`, `severity`, `gate`, `title`, `measured`, `target`, `detail`, `anchor`), failures first; an output-check failure replaces the Gate A finding it explains. `not_measured(harness_groups)` lists the Gates left out and why.
- ✨ **`deck` profile** — slide decks are detected (`detect_task_kind`) and Gate G is not applicable (slides carry no reasoning sentences); markup-heavy HTML is detected as `structured`.
- ✨ **Single-output report** — `mode="single"` shows a "What to check" card right after the verdict: each finding with what was measured, the target, the figures not found in the evidence and a link to its Gate section, plus the Gates not measured and why.
- ✅ Korean business golden set with output checks: **14 of 15** judged right (`tests/test_v130_output_signals.py`); `bad_wrong_numbers` stays a strict xfail — its wrong figures are one sum / difference away from the evidence. 15 new tests.

## v1.2.2 (2026-12-08) — host integration without workarounds: pre-record hooks, per-task pricing, report targets & single-output mode

Driven by a production Korean human/AI work platform that evaluates every AI output as it is produced (online, one output at a time). To get usable results it had to replace `record_task`, rebuild frozen `TaskResult`s with `dataclasses.replace`, overwrite `token_tracker.pricing` and wrap `utils.targets.load_targets`. Each now has an official replacement; defaults are unchanged.

- ✨ **Pre-record hooks** — `PerformanceMonitor(pre_record=[fn])` / `monitor.add_pre_record(fn)`; `fn(task_result, options) -> task_result` runs at the start of `record_task`, and `options` (`ground_truth`, `context`, `expected_elements`) may be edited.
- ✨ **`agent_evaluator.task_transforms`** — `with_scoring_text` (score the visible text, e.g. an HTML deck's), `with_outcome(verified=, success=)`, `with_sla_class` (re-grade latency against an SLA class), `with_pricing` (per-task price or `"unknown"`). Each returns a copy.
- 🐛 **No guessed costs** — a task priced `"unknown"` is not costed; token stats gain `unpriced_tasks` and `cost_known`. Reports show "Total Cost unknown", drop the cost-efficiency block and the "At 100,000 calls this configuration costs about $…" projection (it used the Claude Sonnet default for free local-model runs).
- ✨ **`gate_c_include_sla=False`** — Gate C leaves latency to Gate D, so one slow answer is not reported by two Gates. Default unchanged (`True`).
- ✨ **Report options** — `generate_comprehensive_html_report(monitor, targets=…, mode=…)`. `targets` (`{"gate_default", "gates", "note"}`) replaces `.aoo/targets.json` and the next-action card says where they come from. `mode="single"` (one production output): "No issues found / Review this output / Check this output" instead of a deploy verdict, and eval-set sections (freshness, path-to-green fix plan, briefs, proof panel, sample guidance, history, experiments…), the sample-size confidence badge, the narrative banner and CLI commands are left out.
- 🐛 **Accuracy is "not measured" without a ground truth** — `accuracy_score` defaults to 0, so reports showed "Accuracy 0.0%" and ranked "low accuracy" as the top fix. `get_accuracy_scores()` gains `measured_count`; failure reasons and low-scorer selection only use accuracy for tasks with a ground truth.
- 🐛 **Gate D formula shows the real latency bar** — details gain `p95_threshold_s`; the report's "1 − P95/10s · 10s baseline ceiling" was fixed text (and its contribution was recomputed against 10s even when the SLA bar was 30s or 60s).
- 🐛 **Phone width** — wide tables scroll inside their own box; the page no longer scrolls sideways at 400px.
- ✅ **Korean business golden set** (`tests/data/golden_ko_business.json`, 15 labelled outputs): 9 verdicts pinned, 5 known gaps as strict xfails (HTML deck, truncated deck, empty answer, work notes, wrong figure) — fixing one fails the run until it is pinned. 26 new tests in `tests/test_v122_host_integration.py`; `harness_groups.schema.json` adds `D.details.p95_threshold_s`.

## v1.2.1 (2026-12-07) — LLM-judge explainability now reaches Gate G

Fix found by running the 1.2.0 judge on a production Korean platform's golden set (15 human-labelled outputs, local 35B judge): with `judge_criteria=["explainability"]` the judge ran and scored every output, yet Gate G was identical with and without it.

- 🐛 **Judge explainability score was read from the wrong key.** `LLMJudge` stores `judge_criteria` scores under `scores["criteria_scores"]`, but `explainability_value()` read only `scores["explainability"]`. It now falls back to `criteria_scores["explainability"]`.
- 🐛 **The running Gate G aggregate ignored the judge.** `GateGSharedAgg.update()` — the aggregator `_compute_harness_groups` uses in both `retention_mode`s — averaged only the marker-check score (`extra["explainability"]["score"]`), so the v1.2 blend in `explainability_value()` was never applied to the report. It now averages `explainability_value(task)` (the check, the judge, or their `llm_blend_weight` blend). **Scoring change** only for monitors with the judge on and `"explainability"` in `judge_criteria`; without the judge Gate G is unchanged.
- ✅ 3 end-to-end tests (`tests/test_v12_precision.py`) through the real judge output shape, `record_task` and `generate_report()` in both retention modes — they fail on 1.2.0. The 1.2.0 unit test hand-built `scores["explainability"]` and called `explainability_value()` directly, which hid both defects.

## v1.2.0 (2026-12-07) — v1.2 scoring: verified-outcome Gate A, non-answer detection, measurement states, per-Gate isolation, local-model judge, profiles

Accuracy release (Phase 1 of the "precise and flexible SDK" plan), driven by measurements on a Korean multi-agent platform (39 agents, 8 pipelines). Scoring rules change by default — reports carry `overall.scoring_version = "1.2"`, so do not compare `overall` scores across versions; every change has an opt-out.

- 🐛 **Scoring change — Gate A counts TCR only over verified outcomes** (`PerformanceMonitor(gate_a_tcr_mode="verified")`, default). A task that merely returned without error is not evidence its goal was met, but under v1.1.x it counted as a success, so the 0.4 TCR weight was granted to any answer — measured: a reply that only asked six clarifying questions passed Gate A, and TCR was 100 for every one of 39 agents. A task now counts toward TCR when its outcome was checked: an explicit failure (`success=False` — exception or guard), a ground truth, an LLM-judge score, `extra["expected_elements"]`, or `extra["outcome_verified"]` (new, caller-set). With no verified task the TCR component is left out and Gate A is the mean of its other components. New public helper `gate_a_goal.aggregate.has_outcome_signal()`; Gate A details gain `tcr_mode`, `verified_tcr_pct`, `verified_tasks`, `tcr_component_used` (raw `tcr_pct` is still reported). Opt-out: `gate_a_tcr_mode="legacy"`.
- 🐛 **Scoring change — non-answers score 0 completeness** (`ResponseQualityEvaluator(non_answer_detection=True)`, default; new public helper `is_non_answer()`). A response that asks for information or a choice instead of doing the task — a deferral/clarification cue ("please provide", "알려주시면", "붙여넣어 주세요", "어느 쪽…") and 40% or more of its text spent asking — gets completeness 0 and `non_answer: true` in the evaluation. Measured by text length, not sentence count, so FAQ-style "Q: …?" headings with long answers are not affected; an "open questions" section after a delivered answer and a closing offer ("Let me know which chart you want.") do not count as asking. Calibrated on 38 real agent answers: the one clarification-only reply is flagged, none of the others — also with a cue sentence appended.
- 🐛 **Gates are computed in isolation.** All seven Gates shared one `try` in `generate_report()`, so one Gate raising dropped every Gate from the report (a field-reported flaky "all Gates not measured"). A failing Gate is now its own group with `measurement.state = "error"` and the exception in `details.error`; the other Gates are still scored, and Gates that read its intermediate values get `None` for them. An aggregation that returns nothing now records `harness_groups_error = {"type": "empty", "task_count": N}` instead of leaving no trace.
- ✨ **Measurement states.** Every Gate group carries `measurement = {"state", "reason"}` — `measured` / `not_applicable` / `no_data` / `error` (until v1.1.3 all three non-measured cases were `score=None` with no reason). `overall` gains `coverage` (`measured`, `applicable`, `ratio`, `by_state`, `reasons` — not-applicable Gates are not counted as missing) and `scoring_version`. Gate F with fewer than two agents is `not_applicable`. New: `PerformanceMonitor(not_applicable_gates={"D": "reason"})` / `monitor.set_gate_not_applicable(gate_id, reason)` to declare a Gate that cannot apply to a run (e.g. latency SLA for a multi-call pipeline stage). `evaluate_gate_scores()` returns `state`/`reason` for unmeasured Gates, and `strict_required=True` no longer fails a not-applicable Gate. New public helpers in `gates/base.py`: `measurement_of()`, `not_applicable_group()`, `error_group()`, `MEASUREMENT_STATES`, `SCORING_VERSION`.
- 🐛 **`lineage.evaluator_config` now includes the Gate weights.** The fingerprint looked up `gate_a_tcr_weight` etc. by public name while they are stored as `_gate_a_tcr_weight`, so they never reached it; it now also records `gate_a_tcr_mode` (the `evaluator_config_hash` changes accordingly).
- ✨ **LLM judge on local / self-hosted models and host transports.** The judge picked its provider from the model name ("claude" / "gpt"), so any local model was "Unsupported model", and a local model would have been charged a made-up price. New `LLMJudge(provider=, base_url=, api_key=, call_fn=, request_timeout=, think=)`: `"ollama"` (native `/api/chat`, JSON output, reasoning off by default, retried without `think` on servers that reject it, `<think>` blocks stripped), `"openai_compatible"` + `base_url` (vLLM, LM Studio, gateways), or `call_fn(system_prompt, user_message, model) -> text | {"text", "input_tokens", "output_tokens", "cost_usd"}` so the host routes judge calls through its own model queue (`provider="custom"`). Local and custom calls cost 0; unknown self-hosted models are never priced. Env: `AGENT_EVALUATOR_JUDGE_PROVIDER=ollama|openai_compatible`, `AGENT_EVALUATOR_JUDGE_MODEL`, `OLLAMA_BASE_URL`, `AGENT_EVALUATOR_JUDGE_BASE_URL`, `AGENT_EVALUATOR_JUDGE_API_KEY`. Pass-through: `PerformanceMonitor(judge_provider=, judge_base_url=, judge_call_fn=, judge_request_timeout=, judge_think=)` and the same fields on `LLMJudgeConfig`. The Phoenix export labels the real provider. Measured on Ollama: `exaone3.5:7.8b` scored a correct answer faithfulness 5 and a contradicting one 0 (3.5–6.6 s).
- 🐛 **Scoring change — Gate G explainability is graded over prose.** One "because" anywhere earned full credit, and code / table outputs scored 0 whatever their quality. `ExplainabilityConfig` gains `graded=True` (reasoning score = sentences with a reason / expected `reasoning_density` × prose sentences), `min_prose_ratio=0.35` (below it the check is `not_applicable`; Gate G is `not_applicable` when every output is), `use_language_packs=True` (ASCII markers on word boundaries — "since" no longer matches "sincere"), and `llm_blend_weight=0.5` (an LLM-judge `explainability` criterion is blended in — `explainability_value()`). Opt-out: `graded=False, min_prose_ratio=0`.
- ✨ **Language packs** (`agent_evaluator.language_packs`): reasoning markers, non-answer cues, claim terms and advice cues per language (`en`, `ko`, `ja`), auto-detected per text; `register_language_pack()` adds languages. The non-answer detector reads its cues from the packs.
- ✨ **Gate B — claimed vs actual tool use** (`eval_tool_claims()`): an answer that quotes the result of a tool that was not called, or whose call failed ("the style checker's verdict: pass"), scores 0 on the new `avg_tool_claim_integrity` component; offenders are listed in `tool_claim_violations`. Opt-in per task with `extra["available_tools"]` (names or `{name: [display aliases]}`) or a precomputed `extra["tool_claims"]`.
- ✨ **SLA classes**: `SLAConfig(sla_class="single_call" | "multi_call" | "local_model" | "long_running" | "none")` sets p95/p99 targets (explicit values win); `"none"` skips the latency check and leaves latency out of Gate D. `register_sla_class()` adds classes.
- ✨ **Evaluation profiles** (`agent_evaluator.profiles`): `qa`, `document`, `code`, `structured`, `message`, `review`, `rag`, `tool_use`, `multi_agent`, `legacy` — which Gates apply, default judge criteria, SLA class (`profile.sla()`), Gate A TCR mode. `PerformanceMonitor(profile="code")`, `profile="auto"` (detected from the tasks at report time, `detect_profile()`), `register_profile()`. Explicit arguments win. Reports carry `overall.profile = {name, auto}`; the lineage fingerprint records the profile and declared not-applicable Gates.
- ✨ **Gate-verdict calibration** (`agent_evaluator.gate_calibration.calibrate_gates()`): per Gate, agreement and Cohen's kappa against human pass/fail labels, false passes / fails and their rates, and the score threshold that would have agreed best (`suggested_threshold`). Unmeasured Gates are counted apart.
- 📝 `harness_groups.schema.json`: optional `measurement` on every Gate, an `error` branch per Gate, the four new Gate A details keys, Gate B `avg_tool_claim_integrity` / `tool_claim_violations`, `overall.coverage`, `overall.scoring_version` and `overall.profile`.
- ✅ 58 new tests (`tests/test_v12_scoring.py`, `test_v12_judge_providers.py`, `test_v12_precision.py`); the full suite has no new failures — the environment-dependent failures (async/MCP) are the same as on v1.1.3.

## v1.1.3 (2026-12-03) — Field findings from a production Korean multi-agent platform

Patch release driven by issues found running the SDK inside HAIR-Platform (a Korean human/AI work platform: chat, multi-agent teams, LangGraph pipelines). No CLI change; the result JSON gains two optional fields (below). **Intentional scoring changes** are marked.

- 🐛 **Gate aggregation failures are no longer silent.** `PerformanceMonitor.generate_report()` swallowed any exception in `_compute_harness_groups` with a *debug* log line, so a report could come back with no Gate A–G scores and no cause. It now logs a **WARNING with the traceback** and puts `extra_metrics["harness_groups_error"] = {"type", "message"}` in the report, so consumers can tell "aggregation failed" from "nothing to measure".
- 🐛 **HTML deliverables are scored on their visible text** (`ResponseQualityEvaluator`, new public helper `scoring_text()`). Tags, CSS and inline scripts used to dilute relevance and inflate word counts — a finished slide deck scored Gate A 0.54. The raw response is untouched. (Downstream code could not work around this itself: `TaskResult` is a frozen dataclass.)
- 🐛 **Scoring change — Gate A completeness without expected elements** is now the share of the request's key words found in the answer (was *words / 150*), via the new `request_keywords()` (Korean particles and request endings removed: `출장비는` → `출장비`, `정리해줘` → `정리`). A short correct answer was penalised (0.68) and long off-topic text passed. `ResponseQualityEvaluator(keyword_completeness=False)` restores the length heuristic. Explicit `expected_elements` / ground truth behave as before.
- 🐛 **Scoring change — relevance matches Korean words with particles attached.** Relevance is now the better of the old whitespace-token overlap and the keyword match, so non-Korean scores never go down.
- 🐛 **Scoring change — degenerate output scores 0** on relevance and completeness: empty text or one sentence making up half or more of 6+ sentences (a generation loop — measured: one sentence repeated 40 times passed Gate A at 0.70). The evaluation carries `"degenerate": true`; helper `is_repetition_loop()`.
- 🐛 **Scoring change — Gate F is "not measured" with fewer than two distinct agents.** A single agent's coordination score was a content-blind constant (e.g. 0.687) reported as a measurement. Gate F now returns `score=None` with `details.not_measured_reason` (schema updated).
- 🐛 **LiveGuardrail: read-only search terms are data, not code.** `ToolParameterSafetyConfig.dangerous_patterns` matched the *quoted search arguments* of `grep` / `rg` / `ag` / `ack` / `git grep`, blocking harmless commands such as searching a codebase for the very patterns being guarded. Those arguments are dropped before matching; options (`rg --pre=CMD`), command substitution (`$(…)`, backticks) and every other command are still checked. Splitting respects quotes.
- 🐛 **Claude Code hook state folder is anchored at the project root.** Session logs and the blocked-attempt audit were written to `<cwd>/.claude/.agent-evaluator/`, so `cd`-ing into a sub-folder created stray state folders inside the repository (seen as untracked files). The hook now walks up to the nearest `.git` / `pyproject.toml` / `setup.py` / `setup.cfg`, falling back to the cwd outside any project.
- ✅ 15 new tests (`tests/test_v113_field_findings.py`); full suite 5,714 passed — the 36 failures in this environment (async/MCP tests) fail identically on v1.1.2.

## v1.1.2 (2026-11-25) — Dashboard fix for current FastAPI, Korean reasoning cues in Gate G

Patch release — no change to the result JSON schema or CLI behavior. One intentional scoring change: Gate G's default Korean `reasoning_markers` (below).

- 🐛 **`agent-eval dashboard` / `create_app()` crashed on current FastAPI.** `serve/server.py` passed `openapi_version="3.1.0"` to `FastAPI(...)`, a constructor kwarg that recent FastAPI releases (0.162+) no longer accept — so a fresh `pip install "agent-evaluator[serve]"` (which resolves the newest FastAPI under the `<1.0.0` cap) raised `TypeError: FastAPI.__init__() got an unexpected keyword argument 'openapi_version'` at dashboard startup. The kwarg is dropped; FastAPI ≥ 0.99 already defaults to OpenAPI 3.1.0 (our floor is 0.110), so the served schema is unchanged. Verified against FastAPI 0.165.0 (full suite: 5,703 passed).
- 🐛 **`ExplainabilityConfig` default `reasoning_markers` now recognise common Korean business-writing reasoning cues** (`근거`, `때문`, `므로`, `이유`, `그러므로`), alongside the existing `왜냐하면` / `따라서`. Korean reports that justify their conclusions with "근거:" sections or "~므로"/"~때문" clauses used to score `explainability = 0` regardless of content — measured in a downstream platform, a finance report that explained its reasoning with `근거`/`므로` scored G = 0.0 and jumped to 1.0 after adding a single `따라서`. **Scoring change:** Korean responses using these cues may now pass the reasoning check where they previously failed; English behaviour and explicitly passed `reasoning_markers` are unchanged.
- 🔧 **`anthropic` dependency cap widened to `<3.0.0`** (was `<2.0.0`, #20) in the core deps and the `[llm]`/`[sdk]`/`[examples]`/`[full]` extras. LLMJudge's Anthropic path (`messages.create`, `content[0].text`, `usage`, `RateLimitError` retry) verified against anthropic 2.14.0.
- 🔧 **CI: pytest matrix pinned to `ubuntu-24.04`.** `ubuntu-latest` now resolves to Ubuntu 26.04, for which `actions/setup-python` ships no Python 3.8/3.9 builds; pinning keeps the declared 3.8+ support actually tested.

## v1.1.1 (2026-09-23) — Harness Autopilot: HITL approval queue, full CRUD, and CLI↔dashboard parity

Feature release, entirely additive/opt-in — no change to Gate scoring, result JSON schema, or existing CLI behavior. New `agent-eval autopilot` subcommand: a lightweight governance layer that connects agent-evaluator's own evaluation data (Gate scores, `--hold-on-undecided` exit-75 holds, team claims) to a team's HITL approval process, independent of any specific SDLC methodology (BMAD, Spec Kit, or none). This release folds in the full round of hardening found via a real multi-week, 44-chapter end-to-end use of Autopilot (phase 0→8) in the AOO Stack workbook — CRUD completion, task-lifecycle management, phase-drift detection, decisions/skills tooling, and full CLI↔dashboard write parity. Everything below shipped together as one unreleased feature, so items that would otherwise read as "bug fixes" are folded in here rather than split into a separate section — there's no prior public behavior to regress against.

### New: `agent-eval autopilot`

- ✨ **Multi-task / multi-team registry, full CRUD** — `.aoo/tasks/<id>.json` + `.aoo/team.json`, AC/AOO platform-neutral. `install` / `doctor` / `new-task` / `add-member`, plus full CRUD: `remove-member` / `update-member` / `update-task` / `list-members` / `list-tasks` / `show-task` / `set-task-status`. The dashboard board hides archived/cancelled tasks by default (`?show_all=1` to include them) and its "+ 새 과제" form takes all 6 owner roles (not just 2), matching the CLI. `update_task()`/`set_task_status()`/`update_team_member()` all accept an optional `changed_by` — previously none of the three recorded who made a change (unlike `transition_phase()`'s `approved_by`/`decide_approval()`'s `decided_by`); stored as `last_updated_by`/`last_updated_at` (+ `status_changed_by` for status changes), with a matching CLI `--by NAME` flag and a dashboard "수정자"/"변경자" field. The same three also accept an optional `expected_updated_at` for optimistic concurrency — two people editing the same task/member from the dashboard at once would otherwise have the second save silently overwrite the first; a stale value now raises instead (surfaced through the dashboard's error-banner mechanism), reusing a timestamp these functions already keep rather than new lock infrastructure. `remove_team_member()` is deliberately left out of the actor-attribution change — it already documents `team.json` as a history-less snapshot (use git if you need one).
- ✨ **Local dashboard** (`agent-eval autopilot dashboard`, port 8766) — task board, team management, HITL approval queue, phase policy, and an ops view (claims / decisions / rejection-rate), server-rendered against real `.aoo/` files (no JS). Has full write parity with the CLI: creating/editing/archiving a task, editing/removing a team member, opening/deciding/updating/cancelling an approval and transitioning its task's phase, viewing/setting/clearing the phase policy, opening/releasing a claim, recording a deploy decision, and running the `scan-thresholds` sweep are all reachable from the dashboard, not just the CLI. The task detail page shows `phase_history` (who transitioned to which phase, and when) in a "Phase 이력" table — previously only CLI `show-task` displayed it, even though `transition_phase()` records it on every call. A task's `blocking_on` field is computed live from the approval queue (it was never updated by anything before, so the board's "pending approval" badge never lit up). 10 dashboard write routes that used to silently swallow a `ValueError` and redirect back with zero feedback (duplicate task/member id, unknown task/member/approval id, invalid status/platform/role/checklist-status/phase-policy kind, already-decided approval) now show the same `.banner.critical` pattern the other 3 routes already had (`task_error`/`status_error`/`update_error`/`team_error`/`action_error`/`policy_error`, depending on the page).
- ✨ **HITL approval queue** (`.aoo/approvals.jsonl`) — `approvals {open,list,decide,update,cancel}`. Checklist auto-scoring + `[NEEDS CLARIFICATION: ...]` tag detection keep a draft out of the human queue until it's ready; `--checklist-item "LABEL:STATUS"` splits on the **last** colon (a label containing its own colon no longer truncates and silently blocks forever) and rejects an invalid `STATUS` immediately. `required_approvals` (default 2 for `deploy`/`release_hold`) enforces dual sign-off by two distinct approvers — the dashboard's decide form used to hard-code `decided_by="local-reviewer"`, making that structurally impossible through the UI; it's now a real input. The open-approval form (CLI `--required-approvals N` / dashboard field, blank keeps the kind's default) can escalate a normally single-approval kind to dual sign-off for one specific request. `approvals update` fixes a draft's checklist without redrafting from scratch; `approvals cancel` withdraws a `draft`/`pending` request (new terminal status `cancelled`, excluded from the rejection-rate denominator — a withdrawal isn't a rejection). `approvals list` (pending-only by default) now nudges when draft approvals exist but are hidden.
- ✨ **`approvals scan-thresholds`** — detects a repeated `--hold-on-undecided` exit-75 reason (5+ occurrences) in `.aoo/decisions.jsonl` and idempotently opens a `threshold_review` approval (4-step checklist, `--no-checklist-gate` if it shouldn't gate "ready for review" — the internal `open_threshold_reviews()` used to always pass `gate_on_checklist=False` with no way to override it for a manually-opened kind). Deduplicates on the repeated reason itself rather than a title string with the count baked in (previously the same card could duplicate once a reason recurred past its original count). No new scoring — reads the existing decision ledger only. Also runnable from the approvals page (a "스캔 실행" form).
- ✨ **`skills detect` / `skills scaffold`** — read-only detection of repeated approval-checklist shapes as skill candidates (counted per distinct `task_id`, so a checklist mistake redrafted several times doesn't look like a repeated cross-task pattern), plus `scaffold --name NAME` to write a `Skills/<name>/SKILL.md` stub from a candidate (TODO markers left for a human; never auto-finished). `skills detect`'s candidates now also show up in a read-only card on the dashboard's approvals page; `skills scaffold` (which writes a file) stays CLI-only by design — creating a skill is still a deliberate human step.
- ✨ **`phase transition --require-approval KIND`** — opt-in gate that refuses a task's phase transition unless an approval of that kind is `approved` for that task (the task-existence check now runs before this, so transitioning a nonexistent task gives the right error instead of a misleading "no approved approval" one). Warns (never blocks) on a backward or skipped transition. `phase policy set --to N --require-approval KIND` declares this once per project instead of remembering the flag on every call; the dashboard's phase-transition form now consults this policy too (it used to ignore `.aoo/phase_policy.json` entirely, silently bypassing a declared project policy whenever someone transitioned a phase from the dashboard instead of the CLI) — the task detail page shows the active policy as a hint, and the ops page gets a Phase 정책 card to view/set/clear it. `doctor --stale-days N` / standalone `phase check` flag a task that has sat in its current phase too long — the first signal that a task's declared phase may have silently fallen behind the actual work; the board's stale badge and the task detail page's stale banner take a matching `?stale_days=` dashboard param (previously hardcoded to 7.0).
- ✨ **`phase transition --require-gate-ready {yes,no}`** — a second, independent opt-in phase gate alongside `--require-approval`, this time checking the SDK's own Harness Gate A–G verdict instead of a HITL approval. Until now, Autopilot's phase gate could only ask "did a human approve this?" — the actual Gate readiness verdict recorded in `.aoo/decisions.jsonl` (via `gate --decision-log`) was never consulted, so a task could be pushed all the way to phase 8 (운영) even with the latest gate run at `verdict_level="not_ready"`. This checks the most recent `gate_run`: passes if its `verdict_level` is `"ready"` (and a human hasn't explicitly `rejected`/`held` it), or if a human has explicitly `accepted`/`overridden` it regardless of verdict — the human's final call always wins over the automated verdict, in either direction. No new scoring: reads `summarize_decisions()`'s existing `last` gate-run/outcome pairing. `phase policy set --to N --require-gate-ready` / `--clear-gate-ready` declares it once per project (independent of the approval-kind policy — a phase can have either, both, or neither); the dashboard's phase-transition form and the ops page's phase-policy card both got matching controls. Along the way, `set_phase_policy()` — which used to overwrite `.aoo/phase_policy.json` with only its own `gates` key — was fixed to preserve the rest of the file, since adding a second policy axis (`gate_ready`) to the same file would otherwise have one axis silently erase the other every time it was written.
- ✨ **`agent-eval autopilot decisions {list,record}`** — the deploy-decision ledger commands, reachable under the `autopilot` tree (`--log` defaults to `.aoo/decisions.jsonl`); the original top-level `agent-eval decisions ...` still works unchanged. `decisions record` now requires an explicit `--gate-run-id` whenever 2+ gate runs are pending, instead of silently picking "the latest." The ops page has a matching "결정 기록" form (previously read-only), populated with the pending gate run(s) to choose from, plus a "Gate 점수" column showing each row's Gate A–G scores inline (raw values, `—` for an unmeasured gate) — that data has been in `gate_scores` on every `gate_run` entry since `--decision-log` shipped, it just was never rendered on the dashboard.
- ✨ **Claims lifecycle** — `claims add/list/release/audit` plus `agent-eval claims enable-live-check --config PATH` (merges a `{"team_concurrency": {...}}` block into an existing guardrail config JSON via a safe deep-merge, never overwriting a key already set); `claims add` warns (non-blocking) on scope overlap with an existing active claim. The ops page can open/release a claim directly (`append_claim()` didn't create `.aoo/` if it didn't exist yet — the CLI already worked around this with `mkdir`; the dashboard route does the same), shows the same TTL-exceeded / overlapping-scope violations `claims audit --ttl-hours` catches (previously CLI-only), and can filter the claims table to one developer via `?claim_developer=` matching CLI's `--developer NAME` (display-only — the TTL/overlap audit still always runs against every active claim, since that's a project-wide signal, not a per-developer one).
- ✨ **Principle-6 self-check** — the ops page shows the rolling approval rejection rate and flags a "rubber-stamp" warning once 5+ decisions have a 0% rejection rate. Also surfaces a `stuck_in_draft` count next to that rate — the existing rate only counts *decided* approvals, so a project whose real rejections happen at the `draft` stage could show a misleadingly clean 0%.
- ✨ **Ops page "개선 실험" card** — a read-only view of `.aoo/experiments.jsonl`'s open hypotheses (`agent-eval experiment register` / `improve start`), each row showing its target Gate, target field, predicted delta, note, and — matched by filename convention (`<gate>_<kind>_<experiment_id>.md`) — the corresponding `.aoo/improve/*.md` proposal stub if one exists. The ops page already gathers every other piece of `.aoo/` governance state (claims, decisions, phase policy, rejection rate) in one place; this was the one piece of `.aoo/` state a team could be sitting on without any Autopilot surface ever mentioning it. Registering, resolving, and applying an experiment/proposal all remain CLI-only — this card creates nothing.
- 🔧 **CLI plugin architecture** — `agent-eval autopilot` registers through the `agent_evaluator.cli_plugins` entry-points group (`pyproject.toml`) instead of a hardcoded import in `cli/main.py`, so it can move to a separate distribution later without touching `main.py`.
- 📝 4 new Skills (`unattended-session-recovery`, `checklist-confidence-audit`, `threshold-realism-review`, `sync-drift-check`) and internal documentation of the SDK contract (`team_concurrency`/`decision_ledger`) and `.aoo/*.jsonl` formats Autopilot depends on. `--help` text for `autopilot`/`claims` (subcommand one-liners, `Examples:` epilogs) and the top-level `agent-eval --help` (which never listed `autopilot` at all) brought up to date with everything in this release.
- ✨ **10 more Skills backported into `Skills/`** (now 15 total): `harness-gate-ci`, `claims-audit-ci`, `abtest-decision-workflow`, `gate-improvement-loop`, `recommend-fix-workflow`, `spec-driven-artifacts`, `tdd-ai-workflow-checklist`, `liveguardrail-standard-config` (from the Harness Methodology book's procedural skill set) plus `config-silent-noop-check`, `eval-run-directory-hygiene` (surfaced during the AOO Stack workbook's real Autopilot use) — each wraps an `agent-eval` CLI workflow (gate CI, claims audit CI, A/B-test decisions, the improve/recommend-fix loop, spec-driven artifacts, TDD-with-AI checklists, LiveGuardrail config, silent-noop config checks, eval-run directory hygiene) and is host-neutral (works the same under `agent-eval opencode` and `agent-eval claude`, since both wrap the same CLI layer). The book's `human-approval-loop` skill (intentionally not backported — its DIY approval loop is now superseded by Autopilot's own `.aoo/approvals.jsonl` + `decide_approval()`) gained a note pointing to Autopilot as the primary path, keeping the DIY template only for projects without Autopilot installed.
- 🐛 **Packaging fix: `Skills/` is now bundled in a real `pip install`.** `agent-eval autopilot install`'s skill-copy step resolved its source path via `Path(__file__).resolve().parents[2] / "Skills"` — correct only for an editable checkout (`pip install -e .`), where the repo's directory layout is preserved. A real, non-editable install places `agent_evaluator/` directly under `site-packages/` with no sibling `Skills/` directory, so every real `pip install` user got the skill-copy step silently finding nothing. Fixed by shipping `Skills/` as package data (`agent_evaluator/skills/`, via `pyproject.toml`'s wheel `force-include` + a matching sdist `include`) and resolving it through `importlib.resources` first, falling back to the repo-root `Skills/` for editable/dev checkouts (`_resolve_skills_root()`). Verified against a real (non-editable) wheel install in a throwaway venv, not just unit tests.
- ✨ **`agent-eval autopilot install` now installs every bundled skill**, not just `harness-autopilot` — and a new `agent-eval autopilot skills install [NAME|--all] [--platform ac|aoo]` subcommand re-fetches one skill (or the full set) into an existing project after the fact, e.g. once an SDK upgrade ships new skills.

### Compatibility

All of the above is additive/opt-in — no change to Gate scoring, result JSON schema, or existing CLI/dashboard behavior when the new flags/subcommands/routes aren't used. `.aoo/tasks/*.json` files without a `status` field are treated as `active`; `team.json`/`approvals.jsonl`/`claims.jsonl`/`decisions.jsonl` schemas are otherwise unchanged; `transition_phase()`/`open_approval()`/`decide_approval()` behavior is byte-for-byte unchanged when the new arguments aren't used.

## v1.1.0 (2026-09-11) — LiveGuardrail discovery & durability hardening

Feature release. Opt-in beyond two default changes (`tool_guard(audit_blocked=True)`, arg-excerpt capture on a host-less block) — everything else leaves the result JSON byte-identical, no `schema_version` bump.

- **`tool_guard(audit_blocked=True)` is now the default** (was `False`) — a blocked call now always leaves an audit trail even with no host and no visible message; it also now captures an `arg_excerpt`, matching the Claude Code/OpenCode host bridges.
- ✨ **`LiveGuardrail(on_block=...)` / `webhook_on_block(url, timeout=3.0)`** — fires immediately on a block, on a daemon background thread, every exception swallowed (fail-open) — an out-of-band safety net independent of the calling agent's own error handling.
- ✨ **`live_guardrail_session(audit_log_path=...)`** — flushes any blocked attempts recorded in that `with` block to an append-only JSONL file on exit (success or exception); a length-watermark avoids double-flushing on guardrail reuse.
- ✨ **`list_violations()`** (+ MCP `list_violations` tool + `agent-eval {claude,opencode} violations` with no query) — browse recent blocked/observed history without needing a keyword first (`--since`/`--gate` to narrow). `search_violations` remains the keyword path.
- ✨ **`{claude,opencode} doctor`** now proactively reports the audit DB's row count and most-recent timestamp instead of waiting to be asked.
- 🔧 **`blocked_attempt_capture.max_chars` 240 → 500**, new opt-in `report_max_chars` (a longer capture ceiling for the HTML report / `blocked-detail` deep-dive; defaults to `max_chars`).
- ✨ **`insights.blocked_attempts_audit`** — an above-the-fold HTML report banner + a Governance evidence-group section (auto-opened) so a session with clean Gate B/E scores still visibly shows a blocked attempt; blocked attempts are deliberately excluded from Gate scoring.

## v1.0.6 (2026-09-10) — maintenance: module split · CLI help accuracy

Maintenance release. **No behaviour, public-API, or `schema_version` change** — the result JSON stays byte-identical. Every documented import path is preserved.

### Internal structure

- **`decorators.py` split** (8,721 → 6,034 lines). Two new modules, both re-exported from `decorators.py`:
  - **`agent_evaluator/framework_adapters.py`** — the 24 `_extract_<fw>_metadata` adapters, `_FRAMEWORK_ADAPTERS` / `_FRAMEWORK_ADAPTER_META`, `_auto_detect_framework`, `_safe_adapter_call`, `get_framework_info`.
  - **`agent_evaluator/_eval_shared.py`** — `EvalMetadata`, `TurnMetadata`, `_split_raw` / `_normalize_task_type`, and the raw-response readers (`_is_*_response` / `_extract_*_tokens`).
  - Dependency graph is acyclic (`_eval_shared` ← `framework_adapters` ← `decorators`). `from agent_evaluator.decorators import EvalMetadata` / `_extract_langchain_metadata` / `_FRAMEWORK_ADAPTERS` / … all still work.

### Fixes

- **`agent-eval --help`** — the command summary block now lists `decisions` and `feedback` (previously only in the auto-generated usage line), and shows `dataset review-candidates` / `improve apply-verify` / `{claude,opencode} test-config`.
- **`_integration_health.py`** — `render_config_test_table` annotated `list[str]`, clearing 3 `reportArgumentType` warnings.

## v1.0.5 (2026-09-09) — Harness Methodology alignment · development-support framework · HTML report as instrument

Feature release. All additions are **opt-in** — with defaults unchanged, the result JSON stays byte-identical and no `schema_version` bump is needed (new `insights` keys are additive, `additionalProperties: true`). Two new CLI subcommands (`decisions`, `feedback`); `agent-eval --help` now lists 18.

### Harness Methodology alignment

- **`agent-eval gate --hold-on-undecided`** — a would-be PASS whose pass-rate Wilson CI straddles the TCR target (or flips within ±0.05 of the gate line) returns **exit 75** ("hold for human review", BSD `EX_TEMPFAIL`). Never overrides a real fail (1–4). Surfaces as `insights.verdict.decision_ready` + `verdict.undecided_reason`.
- **`agent_evaluator.repeat.run_repeated(fn, k)` / `summarize_repeated(runs)`** — call a full eval K times, fold into a verdict-stability summary (`flip_rate` · `tcr_stddev` · `unstable_tasks`) at `insights.nondeterminism_repeat`. Release-candidate / nightly only; idempotent agents only.
- **`create_taskresult(acceptance_criteria=[...])`** → `insights.acceptance_coverage` ("N of M met" per task, keyword match). Display only — not a Gate score.
- **`LiveGuardrail(human_only_patterns=[...])`** — a substring match (e.g. `"terraform apply"`) blocks the call with `gate="B"` and turns the agent back (no wait for approval).
- **`circuit_breaker_recover_after`** (default 2× the trip threshold = 10) — that many consecutive clean tool calls auto-lifts observe-only; `0` keeps it sticky for the session.
- **Claude Code hook: `PreToolUse` replays only the last `live_loop_window + 5` records** (windowed loop detection is the only history-dependent live check) — O(n²) → O(n). Full replay only when deadlock / privilege-escalation / tool-chain / cumulative-scope checks are configured, or at `SessionEnd`.
- **`insights.efficiency_opportunities[].kind == "tier_downshift"`** — a `task_type` that passes with ≥0.85 margin (n≥3) while costing as much as the hardest slice gets a "try a smaller model" signal.
- **`recommend_fix` MCP** appends this project's `.aoo` improvement track record ("config change on Gate E: 3/4 confirmed, mean Δ+0.05, n=4") when `experiments.jsonl` / `recommendation_outcomes.jsonl` carry resolved verdicts.

### Development-support framework

- **`create_taskresult(covers=[req_id])` + `agent-eval gate --requirements docs/REQ.txt --require-spec-coverage`** → `insights.spec_coverage`; **exit 4** if any `REQ-ID:` line has no golden case declaring it.
- **Deploy-decision ledger** — `agent-eval gate --decision-log .aoo/decisions.jsonl` appends the gate run; **`agent-eval decisions {list,record}`** records the human outcome (`accepted` / `held` / `overridden` / `rejected`). Surfaces as `insights.deploy_decision`. Does not change the exit code.
- **`lineage.eval_set_hash` + `insights.eval_set_delta`** — when the eval set changed between two runs, splits TCR movement into `attributable_to_agent_pp` vs `attributable_to_eval_set_change_pp` (Oaxaca-style, on the shared task_ids, no re-run).
- **Production candidate queue** — `StreamingEvaluator(golden_candidate_sink="results/golden_candidates.jsonl", candidate_confidence_threshold=0.6)` routes errored / low-confidence / anomaly-flagged tasks to a review queue; **`agent-eval dataset review-candidates … --accept/--reject/--defer`** is the human step. Nothing auto-promotes.
- **Thin fault-injection harness** — `agent_evaluator.gates.fault_injection` (`FaultInjectionConfig(tool_failure_rate, added_latency_ms, fail_tools, seed)` · `fault_injection_session()`), passed to `tool_guard(fault_injection=)` / `@agent_eval(fault_injection=)`. Seeded-RNG sleep/raise **after** a call already passed `check_before_tool_call()` — never touches the blocking path. Injected failures flow to Gate C/D scoring unchanged.
- **`agent-eval {claude,opencode} test-config <cases.yaml>`** — assert the resolved guardrail config against `{tool, args?, expect: allow|deny, gate?}` cases; exit 1 on any mismatch.
- **`agent-eval feedback export-preferences <path> --out prefs.jsonl`** — A/B preference rows (`pairwise_judge` / `annotation` / `contrast_pair`) → JSONL. Export only, no training.
- **`agent-eval improve apply-verify <result> --proposal <gate> --eval-cmd "…"`** — applies one proposal's diff in a detached `git worktree` at HEAD, runs the eval there, scores predicted-vs-actual. **Never merges or commits.**

### HTML report as a methodology instrument

- Both report entry points share one `_assemble_report_body(ctx)` laying sections out in **3 tiers** — judgment (verdict + next action + readiness + scorecard) · iteration (lifecycle spine + proof panel) · evidence (6 collapsible `<details>` groups, auto-open on a fail/warn signal).
- **`agent-eval gate --html-out PATH`** also writes the full HTML report; **`--html-summary`** prints a short Markdown block (verdict + path-to-green + the one next command) for a PR body.
- New **`insights.lifecycle_phase`** — which Harness lifecycle phase the run reads as (`analysis` … `operations`), with `signals[]` / `missing[]`. Framing only, no new judgement.
- `_build_report_js` is one inline `<script>`, no external library: copy buttons, expand/collapse-all, sticky mini-verdict bar, a `drawHistory()` Canvas chart of the sibling runs' per-Gate score, a light/dark toggle, a diff-mode toggle, and a `#failure-cases` text filter. The report is fully readable without the script.

### Also

- Report-generation hardening: malformed / partial result JSON no longer crashes the report, `gate`, or the dashboard (nested-`null` → `AttributeError`, `f"{None:+.2f}"`, NaN/Infinity strict-JSON). Dashboard ↔ static-report value parity (Hallucination Rate → mean severity `overall_rate`; Total Tasks → `ResultFile.task_count`).
- `agent-eval --help` / the no-args landing list every subcommand; `agent-eval gate --help` `%%` rendering fixed.
- `agent-eval opencode upgrade` accepts `--with-violation-search` / `--with-recommend-fix` / `--with-ask-insights`.
- `__init__` imports the 33 Harness Configs straight from `gates/`; optional `.eval_config` loaded via `importlib`; ruff safe-autofixes + a tightened quality baseline.
- CLAUDE.md gains a Framework Adapters section.

## v1.0.4 (2026-09-08) — blocked-attempt command detail (Claude Code + OpenCode)

Patch release. No public SDK API, Config, or insight-schema changes.

- A fully-blocked tool call now keeps a short PII-redacted excerpt of its arguments (`blocked_attempt_capture`, on by default; `{"enabled": false}` restores the old behaviour). So `search_violations "rm -rf"` matches on the **command itself**, not just the generic `dangerous tool parameters` reason.
- New `show_violation(task_id)` MCP tool — search results chain into it automatically — plus `agent-eval {claude,opencode} violations [--detail]` / `blocked-detail <task_id>` CLI. Best-effort host-transcript fallback for sessions recorded before capture.
- `agent-eval claude doctor` / `agent-eval opencode doctor` gain a "blocked-attempt capture" live check.
- `blocked_violations` gains an indexed `arg_excerpt` column, auto-migrated in place from the old shape (no `schema_version` bump).

35 new tests (both hosts); full suite 4,976 passing.

## v1.0.3 (2026-09-08) — LiveGuardrail violation-search DB wiring

Patch release. No public SDK API changes, no new/removed Configs or trackers, no `schema_version` bump.

- 🐛 **`agent-eval claude install --with-violation-search` now points the `search_violations` MCP server at the Claude Code batch-report DB.** The server's built-in default is the *OpenCode* report DB (`results/opencode_live_guardrail/opencode_sessions.db`), but a Claude Code install writes its `SessionEnd` batch report to `results/claude_code_live_guardrail/claude_code_sessions.db` — so `search_violations` failed with `unable to open database file`. Both `claude install` and `claude upgrade --with-violation-search` now append the resolved DB path to the MCP registration (an absolute path anchored to the project root for a local install, a relative path for `--global`, honoring a custom `output_dir` in `guardrail_config.json`). `agent-eval claude doctor` flags a registration made before this that still lacks the path. **OpenCode is unaffected** — its plugin's report DB and the MCP server's default already match — and needs no extra configuration.
- 🐛 **`search_violations` degrades gracefully when the history DB does not exist yet.** A not-yet-created (no monitored session has ended) or misconfigured path now returns a plain `No violation history database …` sentence instead of surfacing a raw SQLite `unable to open database file` traceback to the model.
- 🔧 Examples dependency currency — `Evaluator_Examples/requirements.txt` refreshed.

## v1.0.2 (2026-09-04) — Phoenix / OTEL integration

- 🔧 **`arize-phoenix` pin is now Python-version-scoped** (`[otel]` / `[sdk]` / `[examples]` / `[full]`):
  - **3.12+** → `>=15.4.0,<21.0.0` — admits Phoenix v20 (v20's breaking changes — inferences / embeddings / UMAP removal — don't touch the SDK's OTLP + annotation surface); with `openai<3.0.0` the resolver lands on `arize-phoenix 20.3.x`.
  - **3.10 / 3.11** → `>=15.4.0,<19.0.0` — Phoenix **19.11+ and all 20.x require Python 3.12**: `phoenix.trace.dsl.filter._FilterBindings` is a frozen dataclass whose `boolean_names` field defaults to `MappingProxyType({})`, which CPython < 3.12 rejects as a "mutable default" at import — the Phoenix server / `agent-eval monitor` crash on startup. (`MappingProxyType` became hashable in 3.12, gh-87995.)
  - **3.8 / 3.9** → the line drops entirely (`arize-phoenix>=17` needs `arize-phoenix-otel`, which requires Python ≥3.10); only `opentelemetry-*` install. The SDK imports `opentelemetry.*`, never `phoenix`, so `setup_otel()` to a remote / Docker Phoenix or any other OTLP backend still works — this fixes a previously unresolvable `pip install "agent-evaluator[otel]"` on 3.9.
- ✨ **Phoenix annotation delivery — span + trace + session tiers.** `save_to_file()` now also POSTs `/v1/trace_annotations` (per-task) and `/v1/session_annotations` (one rollup row per session: `session_accuracy` / `session_completion` / `session_pass_rate` / `session_latency_s` / `session_hallucination` / `session_quality`), so Phoenix's "Trace / Session annotation scores" panels populate. `annotator_kind` is now `CODE` (deterministic computed values, was `LLM`).
- 🔧 **Annotation POST robustness.** Each POST uses `?sync=true` and retries HTTP 404 (span/trace/session not yet indexed) on an exponential backoff — default `0.5, 1, 2, 4` s, override with `AGENT_EVAL_PHOENIX_ANNOTATION_RETRY_DELAYS`. A one-time `GET {endpoint}/arize_phoenix_version` probe (cached per endpoint) skips the annotation POSTs entirely against a non-Phoenix OTLP endpoint, so `save_to_file()` no longer stalls on a plain collector. Traces/metrics are unaffected — they go out over standard OTLP.
- 🐛 **`agent-eval monitor` console output is now ASCII-only.** The connection box and the "Phoenix Tracing Auto-Refresh" block used box-drawing glyphs, an em-dash (ambiguous width — mis-aligned the box even in a UTF-8 terminal) and status emoji, which rendered as mojibake or raised `UnicodeEncodeError` on a non-UTF-8 console (e.g. cp949). Box now drawn with `+ - |`, status shown as `[ok]` / `[x]` / `[!]`. The 210-char browser-console auto-reload snippet was moved out of stdout (it wrapped into an unreadable blob) into [`Docs/06_OBSERVABILITY.md`](Docs/10_OBSERVABILITY.md); `monitor` now prints a two-line "press F5 when a `[new] project` line appears" note. Applies across `monitor` / `--check` / `--reset` / `--sync-datasets` output.
- 📖 **New doc — [`Docs/10_OTEL_DATA_REFERENCE.md`](Docs/11_OTEL_DATA_REFERENCE.md).** Every span, attribute, child span, metric, and Phoenix annotation the SDK puts on the wire, plus the transport, model-name resolution, size limits, failure isolation, portability to non-Phoenix OTLP backends, and the Python-version constraints.
- ✨ **New example — [`Evaluator_Examples/ch32_ollama_realtime.py`](Evaluator_Examples/ch32_ollama_realtime.py).** Drives a **local Ollama model** (via stdlib `urllib`, no extra deps) through QA / RAG / tool-use / SLA / reliability / a failing case / a multi-turn conversation / a two-agent draft-review loop / a prompt-injection probe — real responses, real token counts (`prompt_eval_count` / `eval_count`), real latencies — with all 7 Gates + hallucination + security + anomaly detection on, then writes JSON + HTML and prints the dashboard / Phoenix follow-up. `model_name="ollama/<model>"` so Phoenix's LiteLLM table groups it under "Top models by tokens" (cost is $0 — accurate for local inference).
- 🐛 **`Evaluator_Examples/ch19_phoenix.py`** now sets `model_name` and includes a failing task + a failing tool call, so the Phoenix **Cost / Top-models / LLM-span-errors / Tool-span-errors** panels populate instead of staying empty.

## v1.0.1 (2026-09-03) — report-generation hardening + dashboard parity

Patch release. No public SDK API changes, no new/removed Configs or trackers, no `schema_version` bump.
Every metric the static HTML report and the dashboard both display now shows the same number, and a
malformed / partial / externally-produced result JSON no longer crashes report generation.

- 🐛 **Malformed-input defense** — an explicit `null` nested block (`accuracy_metrics: null`, `harness_groups: {"A": null}`, `report: null`), a non-dict `tasks` row, or a non-standard `NaN` / `Infinity` token in a result JSON no longer raises. Hardened across `serve/loader.py` (`_mget` / `parse_file` / `_scrub_nonfinite`), `cli/gate.py` + `cli/diagnose.py` (`agent-eval gate` / `diagnose` exit cleanly instead of a traceback), `reporting/comprehensive_report.py` (all `_build_gate_*` helpers), `reporting/history.py`, and `reporting/insights.py` (`build_insights()` "never raises" is now enforced for non-dict input).
- 🐛 **Strict-JSON on write** — `monitor.save_to_file()` recursively sanitizes `NaN`/`inf` → `null` and writes with `allow_nan=False`, so every result file parses in a standard JSON reader.
- 🐛 **Dashboard ↔ static-report parity** — the two surfaces now agree on: hallucination rate (mean per-task severity, not task incidence), task count (`ResultFile.task_count`), per-task fallbacks for TCR / accuracy / latency / tokens / cost when stored aggregates are absent, and all seven Gate detail tables (canonical `avg_*` keys, matching labels/scale/set). The Gate score-breakdown result line no longer prints a false `( … ) ÷ N = <score>%` when the components do not reconcile — it shows `≈ <mean>% · Gate X Score = <score>%` instead.
- ✨ Static HTML report gains an **Overall** scorecard card and **Implicit Feedback** + **Streaming Snapshot** sections (content parity with the dashboard).
- 🔧 **English-only runtime output** — the remaining Korean `warnings.warn()` validation messages in `gates/` are translated; all runtime-emitted text (CLI, HTML, logs, MCP, hook, dashboard `detail`) is now English.
- 🔧 `serve/loader.py` / `reporting/*` type-hint cleanups (Optional narrowing; no behavior change).
- 🔧 Dev-dependency currency: `setuptools` pin scoped to Python ≥ 3.10 so 3.8 / 3.9 CI installs; `anthropic` / `arize-phoenix` / `sentence-transformers` requirement bumps.

## v1.0.0 (2026-08-31) — General Availability

First GA release. Public SDK API is `1.0.0-rc4` unchanged — the delta is the completion of
the insight-delivery layer (`reporting/insights.py::build_insights()` is now a ~62-key
machine-readable hub, every section schema-validated against `agent_evaluator/schemas/insights.schema.json`)
plus two further example-report audit passes. No breaking changes.

- ✨ **User-defined targets / SLOs** — `.aoo/targets.json` via `agent-eval target set`; `agent-eval gate` and every "below target" line now measure against your per-gate / TCR bar, not a fixed 0.7.
- ✨ **Deploy-call robustness** — `threshold_sensitivity` flags a knife-edge readiness verdict.
- ✨ **Eval-set intelligence** — gap analysis + prompt-contamination check, metric signal / redundancy, golden-set health, eval-set-vs-production representativeness.
- ✨ **Failure understanding** — claim-level failure explanation and a single-agent failure taxonomy: 14 modes, each with an owner (prompt / config / data / model / infra) and remediation.
- ✨ **Longitudinal intelligence** — chronic / flapping / recurring failure tracking across sibling runs.
- ✨ **Closed improvement loop** — `agent-eval improve {plan,start,verify,patch}`; improvement priors synthesized from past experiment outcomes.
- ✨ **Partial / mid-run insights** — `build_insights(partial=True)`, `PerformanceMonitor.running_insights()` / `.should_early_stop()` for advisory early-stop in an eval loop.
- ✨ **Provenance** — a `derived_from` on every `next_actions` / `fix_plan` / `recommendations` item.
- ✨ **Judge robustness** and **external reference frame** — `.aoo/reference.json`, percentile vs an industry / historical baseline.
- ✨ **Statistical rigor** — multiple-comparison audit (Welch p-values + `likely_noise` flags), uncertainty budget (where the confidence gap comes from and the cheapest lever to close it).
- ✨ **Ablation hints** — the one prompt line / config knob most implicated in each failure mode.
- ✨ **Within-run contrast pairs** — each worst failure beside its nearest passing task plus a structured diff isolating the likely differentiator.
- ✨ New CLI: `agent-eval benchmark {set,show,clear}`, `agent-eval dataset health`.
- 🐛 **~30 cross-section coherence fixes** from re-auditing the generated example report: Gate A/C/F score-breakdown reconciliation, narrative claim audit, review-queue severity, flaky-fixed failure lineage, cohort "—" for gates a version never measured, and more.
- 📝 Insight-layer field reference documented separately; `insights.schema.json` extended for every new section; `CLAUDE.md` Key Files tree compressed to 1–2 lines per entry.

## v1.0.0-rc4 (2026-08-28) — `doctor` global fallback + hook-docs currency

Follow-up to rc3. No public SDK API changes.

- 🐛 `agent-eval opencode doctor` / `agent-eval claude doctor` (without `--global`) no longer report a hard error when there is no project-local install but a healthy global one exists — OpenCode and Claude Code both auto-load / merge the global location, so `doctor` now checks it and notes "global — no project-local install". `❌` is raised only when neither exists.
- 🔧 `agent-eval opencode install`'s tuning tip corrected — the plugin's `consecutive_repeat_threshold` default is 8 (not 6), and loop identity is tool *name + arguments*, so only N *identical* calls in a row count.
- 📝 `docs/CLAUDE_CODE_HOOKS.md` / `docs/AOO_STACK.md` / `docs/OPENCODE_VS_CLAUDE_CODE.md` currency pass: stale hook-matcher description, out-of-date default `guardrail_config.json` block, and the previous config-in-the-`.ts` guidance were corrected; the new `upgrade`/`doctor`/`uninstall` subcommands were added to the install sections.

## v1.0.0-rc3 (2026-08-28) — Integration Install Lifecycle (upgrade · doctor · uninstall)

`agent-eval claude` and `agent-eval opencode` each gain three subcommands for the LiveGuardrail integration lifecycle, backed by a shared helper module (`agent_evaluator/cli/_integration_health.py`) — pure operational layer, no new judgment logic. No public SDK API changes.

- ✨ **`upgrade`** — edit-preserving refresh after a `pip install -U`. Unlike `install --force`: refreshes stale hook matchers and dead interpreter paths; deep-merges only *new* default keys into `guardrail_config.json` (never overwrites your values, prints the added key paths); re-copies the OpenCode `.ts` only when it's stale and never touches `agent-evaluator.config.json`. `--with-violation-search`/`--with-recommend-fix` re-register those MCP servers (remove + add, refreshing the interpreter path).
- ✨ **`doctor`** — verifies the install actually works, not just that files exist. Static: settings/plugin parse, all 3 hooks registered, matcher current, hook interpreter alive and package importable from it, `guardrail_config` builds via `build_guardrail()` (collects skipped-block warnings), MCP servers registered. Live (in a throwaway sandbox dir, `output_dir` redirected so it's hermetic): runs the *real* registered hook command / stdio bridge with synthetic `PreToolUse`/`PostToolUse`/`SessionEnd` payloads and checks that a benign call is allowed, a destructive command / `WebFetch` is denied (exit 2), and a batch report is written with session state cleaned up. MCP: `initialize` + `tools/list` handshake against each registered server. `--json` (CI), `--no-live`, `--strict`. Exit 1 on any error.
- ✨ **`uninstall`** — reverses `install`: removes only our hook entries from `settings.json` (other hooks untouched), deregisters the MCP servers (`claude mcp remove`; OpenCode has no `mcp remove` subcommand, so it edits `opencode.json`'s `mcp` map directly, leaving `.jsonc` for manual editing), and deletes session state. Keeps `guardrail_config.json` / `agent-evaluator.config.json` unless `--purge`. `--dry-run`, `--yes`. Must be run **before** `pip uninstall agent-evaluator` — the `agent-eval` entrypoint disappears with the package.
- 🔧 `claude mcp add` / `opencode mcp add` — an existing registration is now reported as "nothing to change" instead of a warning plus a manual-command hint.
- 📝 `CLAUDE.md` updated (Common Commands, `cli/` architecture notes, new `cli/_integration_health.py` entry); test-function count 4,090+ → 4,120+ (+45 tests, `tests/test_cli_integration_health.py` new).

## v1.0.0-rc2 (2026-08-27) — Packaging / CI Fixes + LiveGuardrail Bridge Parity

Re-tag of `rc.1` with packaging, CI, and real-time-guardrail bridge fixes found during release validation. No public API changes.

- 🐛 `fix(build)` — pinned `hatchling==1.27.0` so the built wheel keeps `Metadata-Version: 2.4` (newer hatchling emits `2.5`, which some PyPI/pip tooling still rejects).
- 🐛 `fix(ci)` — fixed 3 main-branch CI failures surfaced while triaging PR #10; excluded `serve/templates/*.html.j2` from `coverage.run` (Jinja templates were being counted as uncovered source).
- 🔧 `fix(live_guardrail)` — closed AOO/AC LiveGuardrail bridge parity gaps between the OpenCode plugin and the Claude Code hook path.
- 🔧 `chore(deps)` — `actions/setup-python` 6 → 7.
- 📝 `CLAUDE.md` test-file count corrected (112 → 116).

## v1.0.0-rc.1 (2026-08-27) — Improvement Engine (RCA · Statistical A/B · Recommendations) + Structural Unification

First stable release — `Development Status :: 5 - Production/Stable`. Adds a full diagnosis-and-prescription layer on top of the existing measurement SDK, plus several structural unifications that remove long-standing duplication across Gate judgment paths.

- ✨ **RCA engine** (`agent_evaluator.rca`) — `diagnose()` automates the 3-stage root-cause procedure (detect → attribute → cross-reference) behind a Gate regression; shared-cause check for simultaneous Gate C/D drops; Gate F findings link MAST failure-mode candidates. `verify_recommendation_outcome()` + `record_/load_/summarize_recommendation_outcomes()` close the loop with an append-only JSONL history (`.aoo/claims.jsonl` pattern). New `agent-eval diagnose` CLI and dashboard 🔧 Improve tab expose the same diagnosis. HOTL throughout — candidates and evidence only, never a verdict.
- ✨ **Ontology registry** (`agent_evaluator.ontology`) — `metric_registry.py` consolidates Gate/metric remediation guidance previously duplicated across 3 call sites (HTML report, anomaly explanation, and now `recommend_fix`); `mast_taxonomy.py` seeds Gate F with the MAST 14-failure-mode taxonomy (Cemri et al., NeurIPS 2025).
- ✨ **Statistical A/B testing** — `ab_test()` gained an arbitrary `metric` parameter, Cohen's d effect size, sample-size warnings, and Guardrail Metric (OEC, no implicit `direction` default). New `ab_test_nway()` (N-way pairwise + Benjamini-Hochberg FDR correction) and `ab_test_sequential()` (mSPRT always-valid inference — Monte Carlo–validated at 0.0% empirical false-positive rate vs. 22.0% for naive repeated t-testing under peeking). New `agent-eval abtest` CLI auto-selects two-way / sequential / N-way by file count.
- ✨ **MCP tools** — `recommend_fix` (static Gate/metric remediation lookup, no result file required) registers alongside the existing `search_violations` via `agent-eval opencode install --with-recommend-fix`.
- ✨ `PerformanceMonitor.register_gate()` — plug in independent third-party Gates without forking core aggregation.
- 🔧 **Structural unification** — `gates/base.py::evaluate_gate_scores()` is now the single Gate-threshold-judgment loop shared by `HarnessEvaluationGate.evaluate()`, `QuickEval.gate()`, and `cli/gate.py` (previously three independent implementations of the same loop). `"full"` retention mode (the default) is now genuinely single-pass (45 per-Gate loops → 1) via `_build_full_mode_shared_snapshots()`, with no precision loss.
- 🔧 **Contract hardening** — `schemas/harness_groups.schema.json` formalizes the `extra_metrics.harness_groups` output shape with contract tests; `gates/base.py::_measured()` gives every Gate a consistent "not configured" vs. "configured but no data" vs. "measured" state (fixes a Gate E case that conflated the first two); Config `__post_init__` validation gap closed for the 7 configs that lacked it.
- 🐛 Fixed a real scale bug in `get_comparison()`'s `regression_flags.accuracy_dropped` (0–1 threshold compared against a 0–100 value, so it always tripped); `ab_test()`'s t-test corrected from Student's (equal-variance) to Welch's; Gate B's `gate_b_loop_weight>0` with no loop data now surfaces in `insufficient_data_warnings` instead of silently falling back.
- 🌐 Static HTML report / dashboard / CLI output fully localized to English (previously mixed Korean/English); `LoopDetectionConfig.consecutive_repeat_threshold` default raised 3→6 (loop detection compares tool *names* only, so coarse-tool-granularity agents like OpenCode's single `"bash"` tool were hitting false positives on normal usage — found via live OpenCode+Ollama testing).
- 📝 Removed internal-only references (`SPEC-NNN` ticket IDs, `CLAUDE.md` citations) from all reader-facing docs; new Part VII (Ch28–31) in Media/Book covers the full improvement-engine workflow.
- 📦 Install extras reorganized into 5 intent-based categories (base measurement+diagnosis / SDK / real-time guardrail (`[mcp]`) / your agent's framework / examples+full+dev) in `README.md` and `pyproject.toml`'s comments — no extra names, versions, or package contents changed, purely a documentation/discoverability improvement. Fixed a stale `[mcp]` comment that only mentioned `search_violations` (now also documents `recommend_fix`). `README.md` itself trimmed from 1,421 to a concise, link-out-heavy page; full version history moved to this file.

## v0.9.13 (2026-08-19) — Per-Gate CI Thresholds + Gate D Score Auditability

- ✨ `HarnessEvaluationGate` gained `group_thresholds`/`strict_required` for per-Gate CI thresholds, matching `QuickEval.gate()`/CLI parity; `evaluate()` now returns `threshold`/`not_measured`/`insufficient_data_warnings` per group.
- ✨ `EfficiencyConfig.fallback_reference_cost_per_completion` — configurable Gate D score normalization when `target_cost_per_completion` isn't set.
- ✨ Gate D `details` now exposes `sla_window_penalty`/`sla_budget_penalty`/`perf_score_pre_sla_penalty` for score auditability.
- 🐛 Gate C `retry_consistency` group aggregation now sorts by call time instead of random `task_id`, fixing non-deterministic scoring.
- 📝 `Docs/05_QUALITY_GATE.md` gained a `HarnessEvaluationGate` section; Book Ch07 SLA-penalty and `EfficiencyConfig` fallback misconceptions corrected.

## v0.9.12 (2026-08-19) — OpenCode Plugin Hardening + Harness Method Alignment

- ✨ OpenCode plugin: Slack alerting on blocked tool calls (`AGENT_EVALUATOR_ALERT_WEBHOOK_URL`) and install-time hook-registration self-check.
- 🐛 `EvalDecorator.conversation()` multi-monitor data loss now warns instead of failing silently.
- 🐛 `EvaluationReport.summary()` timestamp serialization crash fixed.
- 🐛 `ch02_quickstart.py` accuracy value permanently pinned at 0.0 — fixed.
- 📝 Docs / `Media/Harness_Method` updated to match.

## v0.9.11 (2026-08-18) — Full-Codebase Pylance Type Audit + Several Real Bugs Fixed

- 🧹 Full-codebase Pylance type audit (trackers, gates, decorators, integrations, `serve/`, CLI, examples, OpenCode plugin) — no intended behavior changes.
- 🐛 Several real bugs found along the way: `PerformanceMonitor.session_tcr`, decorator monitor-list iteration, `dspy_integration`, Gate F type mismatch, `serve/` imports, missing `__all__` exports.
- 📝 Example fixes in `ch11`/`ch19`/`ch26`/`ch27`.

## v0.9.10 (2026-08-05) — README/CLAUDE.md Drift Fixes · trend Duplicate Hint Fix

- 📝 README/CLAUDE.md drift fixed (test count, example count, framework adapter table).
- 🐛 `agent-eval trend --fail-on-regression` duplicate hint message fixed.

## v0.9.9 (2026-07-14) — tool_guard Decorator · Decorator Architecture Fixes · Lint Debt Cleanup

- ✨ `tool_guard` decorator automates the `LiveGuardrail` check → execute → record cycle.
- 🐛 6 decorator-architecture defects fixed alongside `tool_guard`; example bugs fixed in `ch16`/`ch21`/`ch22`.
- 🧹 Lint debt reduced (4,015 → ~1,100 errors); mypy target raised to Python 3.10.
- 📝 Book Ch22–34 examples reorganized to match the current chapter structure.

## v0.9.8 (2026-07-06) — Version-Aware Comparison · Persistent Anomaly Baseline · AOO ADE Local Dev Loop

- 📊 Version-aware comparison: `prompt_version`/`agent_version` filters, pairwise `LLMJudge.judge_pairwise()` A/B testing (`win_rate`).
- 🧪 CI gating: per-version baselines (`--baseline-version`), golden-set regression gate (`--fail-on-golden-regression`).
- 🔁 Persistent anomaly baseline via `rehydrate_from_storage()`.
- 🔗 AOO stack: batch Gate A/D/G integration for OpenCode, `agent_version="auto"` git tagging — see [`Docs/AOO_STACK.md`](Docs/08_AOO_STACK.md).
- 🔒 Team-concurrency & branch-guard hardening; new `agent-eval claims add/list/release/audit` CLI.

## v0.9.7 (2026-07-05) — Local ADE Self-Correction Memory Layer

- 🧠 `ToolParameterSafetyConfig.scope_tool_names` scopes dangerous-pattern checks to specific tools, fixing a false-positive block on unrelated calls.
- 🔍 SQLite backend gained an FTS5 `search_violations()` index over past Gate B/E guardrail violations, plus a stdio MCP server exposing it.
- See [`Docs/AOO_STACK.md`](Docs/08_AOO_STACK.md) for the OpenCode integration these tie into.

## v0.9.6 (2026-07-04) — Real-Time Guardrail API · Gate Package Decomposition · PII Redaction & LLM Judge Trust Tooling

- 🛡️ **`LiveGuardrail`**: new real-time API blocks a single tool call before it executes, reusing the batch Gate B/E checks — see [`Docs/AOO_STACK.md`](Docs/08_AOO_STACK.md).
- 🐛 Fixed a real pydantic-ai 2.x incompatibility (`.data`/`.usage()` → `.output`) that silently corrupted `PydanticAIEvaluator` records.
- 🏗️ Gate A–G scoring logic decomposed out of the `decorators.py`/`monitor.py` God Objects into `gates/gate_x/*` packages — no behavior change.
- 🔒 Opt-in PII redaction at save time; new `LLMJudgeCalibration` judge-vs-human trust harness.
- 🔌 3 new framework adapters (`openai_agents`, `google_adk`, `claude_agent_sdk` — 24 total); CI, Dependabot, and SQLite storage hardening.

## v0.9.5 (2026-06-02) — CLAUDE.md Rewrite · Import Path Fix · Model Name Modernization

- 📝 CLAUDE.md fully rewritten in English with accurate SDK facts.
- 🔧 Fixed decorator import paths in example files (`ch11`/`ch14`/`ch21`) to the public API.
- 🐛 `judge_result` attachment condition relaxed — Gate C LLM-faithfulness filtering now works correctly.
- ✨ `ToolCallAnalyzer` gained `unique_tools` cumulative aggregation.
- 🐛 Fixed Gate G always-fail bug, LLM Judge token budget, and `PlanConfig` defaults.

## v0.9.4 (2026-05-28) — Parallel Execution Bug Fixes · macOS NFD Filename Fix

- 🐛 `@batch_eval(concurrency=N)` sync path: positional-arg calls silently returned empty strings (missing `kwargs` guard).
- 🐛 async path: `item_timeout` was ignored and `on_item_error` was never invoked on item failure.
- 🐛 sync + async: `contexts_arg`/`expected_tools_arg` were passed whole to every worker instead of sliced per item.
- 🐛 `build_pdf_chapters.py` glob pattern now normalizes to NFD, fixing a macOS filename-matching bug on Korean filenames.

## v0.9.3 (2026-05-23) — Gate Attribution Correction · HTML Report Score Breakdown · harness_groups Serialization Fix

- 🐛 `AccuracyEvaluator` now correctly contributes to Gate A (previously silently omitted).
- 🐛 `HallucinationDetector` now also contributes to Gate C faithfulness, not just Gate G.
- 🐛 HTML report breakdown now shows the Accuracy Score (Gate A) and Hallucination Faithfulness (Gate C) rows.
- 🐛 Gate G `hallucination_rate` display fixed (was off by a factor of 100).
- 🐛 `harness_groups` now serialized to JSON so dashboard exports stop using an approximate fallback formula.

## v0.9.2 (2026-05-15) — GPT-5 Standardization · Token Parameter Modernization

- ✨ `gpt-5-nano` adopted as default OpenAI model across library config and all 26 examples; `max_completion_tokens` implemented for GPT-5 API compatibility.
- 🔧 Pricing updated for `gpt-5-nano` ($0.05/$0.40 per 1M tokens); `.env.example` modernized with per-chapter variable mappings for all 26 book chapters.

## v0.9.1 (2026-04-27) — Dependency Restructure · pip Resolver Optimization

- 🔧 Base install reduced to 5 core packages; `[serve]` · `[otel]` · `[pdf]` · `[sdk]` extras split — `[sdk]` transitive package count reduced from 170 to 90.
- 🔧 `arize-phoenix<14.7.0` upper bound pinned to prevent pydantic-ai metapackage pull (lifted in v0.9.3 — resolved in arize-phoenix v15.4.0); openai/langchain ranges narrowed for faster pip resolution (openai candidates 277→37).

## v0.8.x (2026-04-13~23) — Harness Config Unification · Decorator Refactor · Stability

- ✨ 33 Harness Config unified card format; Dashboard reorganized into 3-tier hierarchy with Gate correlation heatmap (7×7 Pearson) and failure cascade tracking; 16 Gate columns added to CSV export.
- 🔧 `RetryConfig` · `LLMJudgeConfig` · `SecurityConfig` structs introduced; `AGENT_EVALUATOR_JUDGE_PROVIDER` env var added; `LLMJudge` multi-model escalation and auto-disable on consecutive errors.
- 🐛 Accuracy F1 overhaul (Token Overlap → harmonic mean); `EfficiencyConfig` / `CostPredictabilityConfig` calculation bugs fixed; example files reorganized into 26 chapter-based `chXX_*.py` structure.

## v0.7.x (2026-04-01~13) — 3 Decorators · 21 Frameworks · OTEL/Phoenix

- ✨ 3 decorator types completed (`@agent_eval` · `@batch_eval` · `@conversation_eval`) with `QuickEval` one-stop facade; 21 framework adapters (LangChain · CrewAI · AutoGen · OpenAI · Anthropic · etc.).
- ✨ `agent-eval monitor` — Arize Phoenix OTEL real-time monitoring; `agent-eval trend` — regression detection with `--fail-on-regression` CI/CD integration.
- 🐛 Critical security tracker bug fixes; LLMJudge G-Eval custom criteria and `faithfulness` scoring added.

## v0.6.x (2026-03-21~04-01) — SDK Stabilization

- LangChain · LangGraph · CrewAI · AutoGen integration · FastAPI dashboard · LLMJudge · ConversationSession

## v0.2.x–v0.5.x — Initial Implementation

- 25 Layer 1/2/3 trackers · initial `evaluation_session` implementation
