"""Did a code change work? — test results, untested changes, requirements (v1.5.0).

A coding agent's answer is not the change itself. What a reviewer wants to know is whether the tests
ran after the last edit and passed, and whether the requirements were addressed. Hosts and coding
agents already have the raw material — the test command's output and the files that were edited.

* :func:`parse_test_output` — counts from pytest, unittest, Jest / Vitest, ``node --test``, Go,
  Cargo, Maven / Gradle summaries.
* :func:`is_test_command` — whether a shell command runs tests.
* :func:`code_outcome` — the stored check ``code_outcome`` from test runs and the order of edits.
* :func:`session_outcome` — the same, from a tool-call log
  (``{"name", "arguments", "stdout", …}``) —
  what LiveGuardrail keeps for Claude Code and OpenCode sessions.

Nothing here runs code; it reads what already ran.
"""

from __future__ import annotations

import re
from typing import Any

_TEST_CMD = re.compile(
    r"(?:^|[\s;&|(])(?:"
    r"py\.?test|python[0-9.]*\s+-m\s+(?:pytest|unittest)|tox|nox|"
    r"(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?test|npx\s+(?:jest|vitest|mocha)|jest|vitest|mocha|"
    r"node\s+--test|deno\s+test|go\s+test|cargo\s+test|mvn\s+(?:-\S+\s+)*test|"
    r"(?:\./)?gradlew?\s+test|make\s+(?:test|check)|rspec|phpunit|dotnet\s+test"
    r")(?:\s|$)",
    re.IGNORECASE,
)
_EDIT_TOOLS = frozenset({"edit", "write", "multiedit", "notebookedit", "apply_patch", "patch",
                         "str_replace_editor", "create_file", "write_file", "edit_file"})


def is_test_command(command: str | None) -> bool:
    """Whether ``command`` runs a test suite (pytest, npm test, go test, cargo test, …)."""
    return bool(_TEST_CMD.search(command or ""))


def _n(m: re.Match | None, group: int = 1) -> int:
    return int(m.group(group)) if m else 0


def parse_test_output(text: str | None) -> dict[str, Any] | None:
    """``{"framework", "passed", "failed", "errors", "skipped", "total"}`` from a test summary, or
    None when no known summary is found. The last summary in the text wins (re-runs)."""
    t = text or ""
    # pytest: "== 12 passed, 2 failed, 1 skipped, 1 error in 3.21s =="
    py = list(re.finditer(r"=+ ((?:\d+ (?:passed|failed|skipped|errors?|xfailed|xpassed|"
                          r"deselected|warnings?)(?:, )?)+) in [\d.]+s", t))
    if py:
        s = py[-1].group(1)
        get = lambda k: _n(re.search(rf"(\d+) {k}", s))  # noqa: E731
        passed, failed = get("passed"), get("failed")
        errors = get("errors?")
        skipped = get("skipped")
        return {"framework": "pytest", "passed": passed, "failed": failed, "errors": errors,
                "skipped": skipped, "total": passed + failed + errors}
    # unittest: "Ran 12 tests in 0.1s" + "OK" / "FAILED (failures=1, errors=2)"
    ran = list(re.finditer(r"Ran (\d+) tests? in", t))
    if ran:
        total = int(ran[-1].group(1))
        tail = t[ran[-1].end():]
        failed = _n(re.search(r"failures=(\d+)", tail))
        errors = _n(re.search(r"errors=(\d+)", tail))
        skipped = _n(re.search(r"skipped=(\d+)", tail))
        return {"framework": "unittest", "passed": total - failed - errors - skipped,
                "failed": failed, "errors": errors, "skipped": skipped, "total": total}
    # Jest: "Tests:       1 failed, 12 passed, 13 total"
    jest = list(re.finditer(r"Tests:\s+(.*?)(\d+) total", t))
    if jest:
        s = jest[-1].group(1)
        passed, failed = _n(re.search(r"(\d+) passed", s)), _n(re.search(r"(\d+) failed", s))
        skipped = _n(re.search(r"(\d+) skipped", s))
        return {"framework": "jest", "passed": passed, "failed": failed, "errors": 0,
                "skipped": skipped, "total": int(jest[-1].group(2))}
    # Vitest: "Tests  1 failed | 12 passed (13)"
    vit = list(re.finditer(r"Tests\s+((?:\d+ (?:failed|passed|skipped)\s*\|?\s*)+)\((\d+)\)", t))
    if vit:
        s = vit[-1].group(1)
        return {"framework": "vitest", "passed": _n(re.search(r"(\d+) passed", s)),
                "failed": _n(re.search(r"(\d+) failed", s)), "errors": 0,
                "skipped": _n(re.search(r"(\d+) skipped", s)), "total": int(vit[-1].group(2))}
    # node --test (TAP): "# pass 12" / "# fail 1"
    node_pass = re.findall(r"^# pass (\d+)", t, re.MULTILINE)
    if node_pass:
        node_fail = re.findall(r"^# fail (\d+)", t, re.MULTILINE)
        passed, failed = int(node_pass[-1]), int(node_fail[-1]) if node_fail else 0
        return {"framework": "node", "passed": passed, "failed": failed, "errors": 0,
                "skipped": _n(re.search(r"^# skipped (\d+)", t, re.MULTILINE)),
                "total": passed + failed}
    # Cargo: "test result: ok. 12 passed; 0 failed; 1 ignored"
    cargo = list(re.finditer(r"test result: \w+\. (\d+) passed; (\d+) failed; (\d+) ignored", t))
    if cargo:
        passed = sum(int(m.group(1)) for m in cargo)
        failed = sum(int(m.group(2)) for m in cargo)
        return {"framework": "cargo", "passed": passed, "failed": failed, "errors": 0,
                "skipped": sum(int(m.group(3)) for m in cargo), "total": passed + failed}
    # Go: per package "ok  \tpkg\t0.1s" / "FAIL\tpkg" — counted as packages
    go_ok = re.findall(r"^ok\s+\S+", t, re.MULTILINE)
    go_fail = re.findall(r"^FAIL\s+\S+", t, re.MULTILINE)
    if go_ok or go_fail:
        return {"framework": "go", "passed": len(go_ok), "failed": len(go_fail), "errors": 0,
                "skipped": 0, "total": len(go_ok) + len(go_fail)}
    # Maven / Gradle: "Tests run: 12, Failures: 1, Errors: 0, Skipped: 0"
    mvn = list(re.finditer(r"Tests run: (\d+), Failures: (\d+), Errors: (\d+), Skipped: (\d+)", t))
    if mvn:
        total, failed, errors, skipped = (int(x) for x in mvn[-1].groups())
        return {"framework": "maven", "passed": total - failed - errors - skipped, "failed": failed,
                "errors": errors, "skipped": skipped, "total": total}
    return None


def code_outcome(
    test_runs: list[dict[str, Any]] | None,
    *,
    edits_after_last_test: int = 0,
    changed_files: list[str] | None = None,
    criteria: list[str] | None = None,
    change_text: str | None = None,
) -> dict[str, Any]:
    """The stored check ``code_outcome``.

    ``test_runs`` — parsed results in order (:func:`parse_test_output`); the last one counts.
    ``edits_after_last_test`` — files edited after that run (their effect is untested).
    ``criteria`` + ``change_text`` — requirements checked by id against the change (advisory).

    ``status``: ``fail`` (a test failed or errored), ``warn`` (no tests after editing files, or
    edits after the last run), ``pass``; ``not_measured`` when no files changed and no tests ran.
    ``reasons`` are short English reasons; hosts word them with ``reason_codes``.
    """
    runs = [r for r in (test_runs or []) if isinstance(r, dict)]
    files = list(dict.fromkeys(changed_files or []))
    last = runs[-1] if runs else None
    reasons: list[str] = []
    reasons_ko: list[str] = []
    codes: list[str] = []
    if last is None and not files:
        return {"score": None, "status": "not_measured", "passed": False, "not_measured": True,
                "reasons": [], "reason_codes": [], "changed_files": [], "tests": None}
    status = "pass"
    score = None
    if last is not None:
        total = int(last.get("total") or 0)
        bad = int(last.get("failed") or 0) + int(last.get("errors") or 0)
        score = round((total - bad) / total, 4) if total else None
        if bad:
            status = "fail"
            reasons.append(f"{bad} of {total} tests failed")
            reasons_ko.append(f"테스트 {total}개 중 {bad}개 실패")
            codes.append("tests_failed")
        if edits_after_last_test:
            if status == "pass":
                status = "warn"
            reasons.append(f"{edits_after_last_test} file edit(s) after the last test run")
            reasons_ko.append(
                f"마지막 테스트 뒤 파일 수정 {edits_after_last_test}건 — 다시 확인 안 함"
            )
            codes.append("tests_stale")
    elif files:
        status = "warn"
        reasons.append(f"{len(files)} file(s) changed and no tests were run")
        reasons_ko.append(f"파일 {len(files)}개를 바꿨는데 테스트를 돌리지 않음")
        codes.append("tests_missing")
    out: dict[str, Any] = {
        "score": score,
        "status": status,
        "passed": status != "fail",
        "not_measured": False,
        "reasons": reasons,
        "reasons_ko": reasons_ko,
        "reason_codes": codes,
        "changed_files": files[:50],
        "tests": last,
        "test_runs": len(runs),
    }
    if status == "warn":
        out["conditional"] = True
    if criteria:
        from agent_evaluator.criteria import check_criteria

        out["requirements"] = check_criteria(change_text or "", criteria, kind="diff")
    return out


def _command(arguments: Any) -> str:
    if isinstance(arguments, dict):
        for key in ("command", "cmd", "script"):
            value = arguments.get(key)
            if isinstance(value, str):
                return value
    return ""


def _edited_path(name: str, arguments: Any) -> str | None:
    if name.lower() not in _EDIT_TOOLS or not isinstance(arguments, dict):
        return None
    for key in ("file_path", "path", "filePath", "notebook_path", "filename"):
        value = arguments.get(key)
        if isinstance(value, str):
            return value
    return name


def session_outcome(tool_calls: list[dict[str, Any]] | None) -> dict[str, Any]:
    """:func:`code_outcome` from a tool-call log in order — each ``{"name", "arguments", "stdout",
    "stderr", "stdout_tail"}`` (LiveGuardrail's record; Claude Code ``Edit`` / ``Write`` / ``Bash``,
    OpenCode ``edit`` / ``write`` / ``bash``)."""
    runs: list[dict[str, Any]] = []
    changed: list[str] = []
    edits_since_test = 0
    for call in tool_calls or []:
        if not isinstance(call, dict):
            continue
        name = str(call.get("name") or call.get("tool_name") or "")
        args = call.get("arguments") if "arguments" in call else call.get("parameters")
        path = _edited_path(name, args)
        if path:
            changed.append(path)
            edits_since_test += 1
            continue
        if is_test_command(_command(args)):
            text = "\n".join(str(call.get(k) or "") for k in ("stdout", "stderr", "stdout_tail"))
            parsed = parse_test_output(text)
            if parsed is not None:
                runs.append(parsed)
                edits_since_test = 0
    return code_outcome(runs, edits_after_last_test=edits_since_test if runs else 0,
                        changed_files=changed)


__all__ = ["code_outcome", "is_test_command", "parse_test_output", "session_outcome"]
