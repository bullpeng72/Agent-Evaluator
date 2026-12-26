# ruff: noqa: E501 — long lines below are embedded JS/regex source shipped verbatim into the
# sandbox, not this module's own code; splitting them would make the ported runtime harder to diff.
"""
agent_evaluator.code_execution
================================
v1.5.1 (SPEC-048) — actually run a deliverable's embedded Python/JavaScript tests, in isolation.

Ported from a production platform where a developer agent's output (a function plus pytest
tests) looked complete and passed every syntax/structure check, but a human had to pull the code
out and run it by hand to learn that only some of the tests actually passed. Static checks
(syntax, structure) cannot tell "looks like it works" from "runs and passes" — this module
closes that gap by actually executing the code.

**Security boundary (do not weaken)**: code an AI agent wrote may be influenced by untrusted
external input (search results, tool output) and must never run on the host unguarded.

- If Docker is available, tests run inside a throwaway container with the network fully
  disabled and CPU/memory/process limits (``--network=none --cpus=1 --memory=512m
  --pids-limit=128``), the work directory mounted read-only.
- If Docker is *not* available, nothing runs by default — :func:`compute_test_execution` reports
  ``not_measured``. A caller may opt into unsandboxed local execution (same trust level as
  letting an admin register a custom Python tool) only by passing ``allow_local_exec=True`` or
  setting ``AGENT_EVALUATOR_ALLOW_LOCAL_CODE_EXEC=1`` — never the default.

The sandboxed container images (``python:3.11-slim`` / ``node:22-slim``) have no network access
to install pytest/Jest, so a small dependency-free replacement runner (supporting ``raises`` /
``mark.parametrize`` / ``fixture`` / ``approx`` / ``skip`` for Python, and ``describe``/``it``/
``test``/``expect``/``jest.fn`` plus Node's built-in ``node:test`` for JavaScript) ships alongside
the extracted code. A test that uses a feature the replacement runner does not support is counted
as an *error*, never silently reported as passing.

Never changes a Gate score — the result is a plain dict a caller attaches to ``task.extra`` (or a
Gate's ``gate_ids``) on their own terms, exactly like the production platform this was ported
from keeps it out of pass/fail judgment unless explicitly opted in.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, cast

TIMEOUT_SECONDS = 60
ALLOW_LOCAL_EXEC_ENV = "AGENT_EVALUATOR_ALLOW_LOCAL_CODE_EXEC"
_MAX_FILES = 12

# ---------------------------------------------------------------- Python extraction

_PY_FENCE_RE = re.compile(r"```(?:python|py)[^\n]*\n(.*?)```", re.DOTALL | re.IGNORECASE)
_FILENAME_COMMENT_RE = re.compile(
    r"^\s*#\s*(?:file(?:name)?\s*:\s*)?([\w./-]+\.py)\s*$", re.IGNORECASE
)
_FILENAME_NEAR_RE = re.compile(r"([A-Za-z_][\w-]*\.py)")
_IMPORT_RE = re.compile(
    r"^\s*(?:from\s+([A-Za-z_]\w*)\s+import|import\s+([A-Za-z_]\w*))", re.MULTILINE
)
_TEST_HINT_RE = re.compile(
    r"^\s*(?:def test_\w+|class Test\w*|import pytest|from pytest)", re.MULTILINE
)


def _stdlib_module_names() -> frozenset[str]:
    """``sys.stdlib_module_names`` only exists on Python 3.10+ — derive the same set on 3.8/3.9
    from the interpreter's own stdlib directory listing instead of hardcoding a version-specific
    list that would silently drift out of date."""
    if hasattr(sys, "stdlib_module_names"):
        return frozenset(sys.stdlib_module_names)
    import sysconfig

    names = set(sys.builtin_module_names)
    stdlib_dir = Path(sysconfig.get_paths()["stdlib"])
    for entry in stdlib_dir.iterdir():
        if entry.name.startswith("_") or entry.name == "test":  # "test" is CPython's own
            continue  # internal test-suite package, not something a deliverable would import
        if entry.is_dir():
            if (entry / "__init__.py").exists():
                names.add(entry.name)
        elif entry.suffix == ".py":
            names.add(entry.stem)
    return frozenset(names)


_STDLIB_MODULE_NAMES = _stdlib_module_names()


def extract_files(content: str) -> dict[str, str]:
    """Splits the deliverable's Python code blocks into named files.

    Names come from (in order): a first-line comment (``# x.py``), a filename mentioned just
    before the block, or — for unnamed blocks — the module name a test block imports.
    """
    files: dict[str, str] = {}
    unnamed: list[str] = []
    for m in _PY_FENCE_RE.finditer(content or ""):
        code = m.group(1)
        first = code.lstrip().splitlines()[0] if code.strip() else ""
        name = None
        fm = _FILENAME_COMMENT_RE.match(first)
        if fm:
            name = os.path.basename(fm.group(1))
        else:
            before = content[max(0, m.start() - 160) : m.start()]
            near = _FILENAME_NEAR_RE.findall(before)
            if near:
                name = os.path.basename(near[-1])
        if name and name not in files:
            files[name] = code
        else:
            unnamed.append(code)
    test_sources = [c for c in files.values() if _TEST_HINT_RE.search(c)]
    test_sources += [c for c in unnamed if _TEST_HINT_RE.search(c)]
    wanted: list[str] = []
    for src in test_sources:
        for a, b in _IMPORT_RE.findall(src):
            mod = a or b
            if (
                mod not in _STDLIB_MODULE_NAMES
                and mod != "pytest"
                and f"{mod}.py" not in files
                and mod not in wanted
            ):
                wanted.append(mod)
    for code in unnamed:
        if _TEST_HINT_RE.search(code):
            files[f"test_generated_{len(files)}.py"] = code
        elif wanted:
            files[f"{wanted.pop(0)}.py"] = code
        else:
            files[f"module_{len(files)}.py"] = code
    return dict(list(files.items())[:_MAX_FILES])


def has_tests(files: dict[str, str]) -> bool:
    return any(
        (n.startswith("test_") or n.endswith("_test.py")) and _TEST_HINT_RE.search(c)
        for n, c in files.items()
    )


def _isolation(allow_local_exec: bool | None = None) -> str | None:
    """``"docker"`` / ``"local"`` / ``None`` (do not execute)."""
    if shutil.which("docker") is not None:
        return "docker"
    allow = (
        allow_local_exec
        if allow_local_exec is not None
        else os.environ.get(ALLOW_LOCAL_EXEC_ENV) == "1"
    )
    return "local" if allow else None


_NO_ISOLATION_REASON = (
    f"No isolated execution environment (Docker) available — set {ALLOW_LOCAL_EXEC_ENV}=1 "
    "or pass allow_local_exec=True to allow unsandboxed local execution"
)


def compute_test_execution(
    content: str, *, allow_local_exec: bool | None = None, timeout: int | None = None
) -> dict[str, Any]:
    """Gate-shaped result of actually running a deliverable's Python/JavaScript tests.

    ``not_measured`` when there are no tests to run, or no execution environment is allowed
    (Context's security boundary — never silently falls back to unsandboxed execution).
    """
    py_files = extract_files(content)
    js_files = extract_js_files(content)
    suites: list[tuple[str, dict[str, str]]] = []
    if has_tests(py_files):
        suites.append(("python", py_files))
    if has_js_tests(js_files):
        suites.append(("node", js_files))
    if not suites:
        return {
            "score": None,
            "status": "not_measured",
            "passed": True,
            "not_measured": True,
            "reason": "No tests (Python/JavaScript/TypeScript) to execute",
        }
    mode = _isolation(allow_local_exec)
    if mode is None:
        return {
            "score": None,
            "status": "not_measured",
            "passed": True,
            "not_measured": True,
            "reason": _NO_ISOLATION_REASON,
            "languages": {lang: {"not_measured": True} for lang, _ in suites},
        }
    languages: dict[str, dict[str, Any]] = {}
    total = passed = 0
    failures: list[dict[str, Any]] = []
    errors: list[str] = []
    for lang, files in suites:
        if lang == "node" and mode == "local" and shutil.which("node") is None:
            languages[lang] = {
                "not_measured": True,
                "reason": "node is not installed — skipping JavaScript tests",
            }
            continue
        if (
            lang == "node"
            and mode == "local"
            and any(re.search(r"\.(?:c|m)?ts$", n) for n in files)
            and not node_supports_typescript()
        ):
            languages[lang] = {
                "not_measured": True,
                "reason": "This server's node does not support running TypeScript (needs 22.6+)",
            }
            continue
        report = (
            run_tests(files, mode, timeout)
            if lang == "python"
            else run_js_tests(files, mode, timeout)
        )
        if lang == "node" and report.get("unsupported_ts") and not report.get("total"):
            languages[lang] = {
                "not_measured": True,
                "reason": (
                    "Contains TypeScript-only syntax (enum/namespace, etc.) that is not "
                    "executed — type-annotation-only TypeScript is"
                ),
            }
            continue
        t, p = report.get("total", 0), report.get("passed", 0)
        languages[lang] = {"total": t, "passed": p}
        total, passed = total + t, passed + p
        failures += [{**f, "language": lang} for f in report.get("failures", [])]
        if report.get("error") or t == 0:
            reason = report.get("error") or "No tests were collected"
            languages[lang]["error"] = reason
            errors.append(f"{'Python' if lang == 'python' else 'JavaScript'}: {reason}")
    measured = [v for v in languages.values() if not v.get("not_measured")]
    if not measured:
        return {
            "score": None,
            "status": "not_measured",
            "passed": True,
            "not_measured": True,
            "reason": "; ".join(v.get("reason", "") for v in languages.values()),
            "languages": languages,
        }
    base = {
        "not_measured": False,
        "isolation": mode,
        "total": total,
        "passed_count": passed,
        "languages": languages,
    }
    if errors or total == 0:
        return {
            **base,
            "score": 0.0 if not total else round(passed / total, 3),
            "status": "fail",
            "passed": False,
            "reason": "; ".join(errors) or "No tests were collected",
            "failures": failures[:5],
        }
    ok = passed == total
    return {
        **base,
        "score": round(passed / total, 3),
        "status": "pass" if ok else "fail",
        "passed": ok,
        "failures": failures[:5],
    }


def run_tests(files: dict[str, str], mode: str, timeout: int | None = None) -> dict[str, Any]:
    timeout = timeout or TIMEOUT_SECONDS
    with tempfile.TemporaryDirectory(prefix="agent_eval_tests_") as tmp:
        work = Path(tmp)
        for name, code in files.items():
            (work / name).write_text(code, encoding="utf-8")
        (work / "pytest.py").write_text(_MINI_PYTEST, encoding="utf-8")
        (work / "_runner.py").write_text(_RUNNER, encoding="utf-8")
        if mode == "docker":
            command = [
                "docker",
                "run",
                "--rm",
                "--network=none",
                "--cpus=1",
                "--memory=512m",
                "--pids-limit=128",
                "-e",
                "PYTHONDONTWRITEBYTECODE=1",
                "-v",
                f"{work}:/work:ro",
                "-w",
                "/work",
                "python:3.11-slim",
                "python",
                "/work/_runner.py",
            ]
        else:
            command = [sys.executable, str(work / "_runner.py")]
        try:
            proc = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=str(work),
                check=False,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            )
        except subprocess.TimeoutExpired:
            return {"error": f"Test execution exceeded {timeout}s and was aborted"}
        except OSError as exc:
            return {"error": f"Could not start the test execution environment: {exc}"}
        last = (proc.stdout or "").strip().splitlines()[-1:] or [""]
        try:
            return cast("dict[str, Any]", json.loads(last[0]))
        except (json.JSONDecodeError, ValueError):
            return {
                "error": "Could not read the test execution result: "
                + (proc.stderr or proc.stdout or "")[-300:]
            }


# ---------- the minimal pytest replacement and runner that ship inside the sandbox ----------

_MINI_PYTEST = r'''
"""Minimal pytest replacement (the sandbox has no pytest and no network to install it) —
supports only raises / mark.parametrize / mark.skip(if) / fixture / approx / skip / fail."""
import math, re as _re


class _Raises:
    def __init__(self, exc, match=None):
        self.exc, self.match, self.value = exc, match, None

    def __enter__(self):
        return self

    def __exit__(self, et, ev, tb):
        if et is None:
            raise AssertionError(f"DID NOT RAISE {self.exc}")
        if not issubclass(et, self.exc):
            return False
        if self.match and not _re.search(self.match, str(ev)):
            raise AssertionError(f"pattern {self.match!r} not found in {str(ev)!r}")
        self.value = ev
        return True


def raises(exc, *args, match=None, **kwargs):
    if args:
        with _Raises(exc, match) as r:
            args[0](*args[1:], **kwargs)
        return r
    return _Raises(exc, match)


class _Skip(Exception):
    pass


def skip(reason=""):
    raise _Skip(reason)


def fail(reason=""):
    raise AssertionError(reason)


class _Mark:
    def parametrize(self, names, values, ids=None):
        if isinstance(names, str):
            names = [n.strip() for n in names.split(",") if n.strip()]
        def deco(fn):
            fn.__dict__.setdefault("_params", []).insert(0, (list(names), list(values)))
            return fn
        return deco

    def skip(self, *a, **k):
        return lambda fn: (setattr(fn, "_skip", True), fn)[1]

    def skipif(self, cond, *a, **k):
        return lambda fn: (setattr(fn, "_skip", bool(cond)), fn)[1]

    def __getattr__(self, name):  # unknown marks (usefixtures, slow, ...) are ignored
        return lambda *a, **k: (a[0] if a and callable(a[0]) and not k else (lambda fn: fn))


mark = _Mark()


def fixture(*args, **kwargs):
    def deco(fn):
        fn._fixture = True
        return fn
    if args and callable(args[0]):
        return deco(args[0])
    return deco


class approx:
    def __init__(self, expected, rel=1e-6, abs=1e-12):
        self.expected, self.rel, self.abs = expected, rel, abs

    def _eq(self, a, b):
        return math.isclose(a, b, rel_tol=self.rel, abs_tol=self.abs)

    def __eq__(self, other):
        e = self.expected
        if isinstance(e, (list, tuple)):
            return len(e) == len(other) and all(self._eq(a, b) for a, b in zip(other, e))
        if isinstance(e, dict):
            return e.keys() == other.keys() and all(self._eq(other[k], e[k]) for k in e)
        return self._eq(other, e)

    def __repr__(self):
        return f"approx({self.expected!r})"
'''

_RUNNER = r"""
import importlib, inspect, itertools, json, os, sys, tempfile, traceback
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pytest

results = {"total": 0, "passed": 0, "failures": []}


def expand(fn):
    params = getattr(fn, "_params", [])
    if not params:
        return [{}]
    combos = [{}]
    for names, values in params:
        nxt = []
        for base in combos:
            for v in values:
                vals = v if len(names) > 1 else (v,)
                nxt.append({**base, **dict(zip(names, vals))})
        combos = nxt
    return combos


def call(fn, kwargs, fixtures, owner=None):
    sig = inspect.signature(fn)
    args = dict(kwargs)
    for name in sig.parameters:
        if name in args or name == "self":
            continue
        if name == "tmp_path":
            from pathlib import Path
            args[name] = Path(tempfile.mkdtemp())
        elif name in fixtures:
            args[name] = call(fixtures[name], {}, fixtures)
        else:
            raise RuntimeError(f"unsupported fixture: {name}")
    return fn(**args)


for fname in sorted(os.listdir(".")):
    if not fname.endswith(".py") or not (fname.startswith("test_") or fname.endswith("_test.py")):
        continue
    try:
        mod = importlib.import_module(fname[:-3])
    except Exception as exc:
        results["total"] += 1
        results["failures"].append({"test": fname, "error": f"import failed: {type(exc).__name__}: {exc}"[:300]})
        continue
    fixtures = {n: f for n, f in vars(mod).items() if getattr(f, "_fixture", False)}
    items = []
    for name, obj in vars(mod).items():
        if name.startswith("test") and inspect.isfunction(obj):
            items.append((name, obj, None))
        elif name.startswith("Test") and inspect.isclass(obj):
            for mname, m in vars(obj).items():
                if mname.startswith("test") and callable(m):
                    items.append((f"{name}.{mname}", m, obj))
    for name, fn, cls in items:
        if getattr(fn, "_skip", False):
            continue
        for kwargs in expand(fn):
            results["total"] += 1
            try:
                if cls is not None:
                    inst = cls()
                    if hasattr(inst, "setup_method"):
                        inst.setup_method(fn)
                    call(getattr(inst, fn.__name__), kwargs, fixtures)
                else:
                    call(fn, kwargs, fixtures)
                results["passed"] += 1
            except pytest._Skip:
                results["total"] -= 1
            except Exception as exc:
                tb = traceback.extract_tb(exc.__traceback__)[-1]
                results["failures"].append({"test": f"{fname}::{name}{kwargs or ''}",
                                            "error": f"{type(exc).__name__}: {exc}"[:300],
                                            "line": tb.lineno})
print(json.dumps(results, ensure_ascii=False))
"""


# ---------------------------------------------------------------- JavaScript (Node) extraction

NODE_IMAGE = "node:22-slim"
_JS_FENCE_RE = re.compile(
    r"```(javascript|js|mjs|cjs|node|typescript|ts|mts|cts)(?![\w-])[^\n]*\n(.*?)```",
    re.DOTALL | re.IGNORECASE,
)
_TS_LANGS = {"typescript", "ts", "mts", "cts"}
_JS_NAME = r"[\w.-]+\.(?:c|m)?[jt]s"
_JS_FILENAME_COMMENT_RE = re.compile(
    r"^\s*(?://|/\*)\s*(?:file(?:name)?\s*:\s*)?([\w./-]+\.(?:c|m)?[jt]sx?)\s*(?:\*/)?\s*$",
    re.IGNORECASE,
)
_JS_FILENAME_NEAR_RE = re.compile(rf"(?<![\w/.-])((?:[\w-]+/)*{_JS_NAME})\b")
_JS_TEST_HINT_RE = re.compile(r"^\s*(?:describe|it|test)\s*(?:\.\w+\s*)?\(\s*['\"`]", re.MULTILINE)
_JS_ESM_RE = re.compile(
    r"^\s*(?:import\s+(?:[\w{}*,\s]+\s+from\s+)?['\"]|export\s+(?:default\b|const\b|function\b|"
    r"class\b|let\b|async\b|\{))",
    re.MULTILINE,
)
# require('./x') / import ... from '../src/x.js' — files are flattened into one directory, so
# relative module specs are rewritten to the actual flattened filenames.
_JS_REL_SPEC_RE = re.compile(r"""(?P<q>['"])(?P<spec>\.{1,2}/[^'"\n]+)(?P=q)""")


def _js_stem(name: str) -> str:
    base = os.path.basename(name)
    return re.sub(r"\.(?:c|m)?[jt]s$", "", base, flags=re.IGNORECASE)


def extract_js_files(content: str) -> dict[str, str]:
    """Splits the deliverable's JavaScript/TypeScript code blocks into named files — naming order
    mirrors :func:`extract_files`. Relative module specs are rewritten to the flattened filenames;
    files using ES module syntax (import/export) keep an ``.mjs``/``.mts`` extension."""
    named: dict[str, str] = {}
    unnamed: list[str] = []
    is_ts: set[int] = set()
    for m in _JS_FENCE_RE.finditer(content or ""):
        code = m.group(2)
        if m.group(1).lower() in _TS_LANGS:
            is_ts.add(id(code))
        first = code.lstrip().splitlines()[0] if code.strip() else ""
        name = None
        fm = _JS_FILENAME_COMMENT_RE.match(first)
        if fm:
            name = os.path.basename(fm.group(1))
        else:
            near = _JS_FILENAME_NEAR_RE.findall(content[max(0, m.start() - 160) : m.start()])
            if near:
                name = os.path.basename(near[-1])
        if name and name.lower().endswith((".jsx", ".tsx")):
            continue  # JSX/TSX need a transform Node can't do — excluded from execution
        if name and re.search(r"\.(?:c|m)?ts$", name, re.IGNORECASE):
            is_ts.add(id(code))
        if name and name not in named:
            named[name] = code
        else:
            unnamed.append(code)
    wanted: list[str] = []
    for code in [*named.values(), *unnamed]:
        if not _JS_TEST_HINT_RE.search(code):
            continue
        for sm in _JS_REL_SPEC_RE.finditer(code):
            stem = _js_stem(sm.group("spec"))
            if stem and stem not in wanted and not any(_js_stem(n) == stem for n in named):
                wanted.append(stem)
    for code in unnamed:
        if _JS_TEST_HINT_RE.search(code):
            named[f"generated_{len(named)}.test.js"] = code
        elif wanted:
            named[f"{wanted.pop(0)}.js"] = code
        else:
            named[f"module_{len(named)}.js"] = code
    files: dict[str, str] = {}
    for name, code in list(named.items())[:_MAX_FILES]:
        esm = bool(_JS_ESM_RE.search(code))
        ext = (".mts" if esm else ".ts") if id(code) in is_ts else (".mjs" if esm else ".js")
        files[_js_stem(name) + ext] = code
    by_stem = {_js_stem(fname): fname for fname in files}

    def fix(sm: re.Match[str]) -> str:
        target = by_stem.get(_js_stem(sm.group("spec")))
        return f"{sm.group('q')}./{target}{sm.group('q')}" if target else sm.group(0)

    return {name: _JS_REL_SPEC_RE.sub(fix, code) for name, code in files.items()}


def _is_js_test_file(code: str) -> bool:
    return bool(_JS_TEST_HINT_RE.search(code))


def has_js_tests(files: dict[str, str]) -> bool:
    return any(_is_js_test_file(c) for c in files.values())


def node_supports_typescript() -> bool:
    """Whether the local ``node`` supports type-stripping (``--experimental-strip-types``,
    22.6+) — Docker's ``node:22-slim`` always does."""
    node = shutil.which("node")
    if not node:
        return False
    try:
        out = subprocess.run(
            [node, "--version"], capture_output=True, text=True, timeout=10, check=False
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    m = re.match(r"v(\d+)\.(\d+)", out.strip())
    return m is not None and (int(m.group(1)), int(m.group(2))) >= (22, 6)


def run_js_tests(files: dict[str, str], mode: str, timeout: int | None = None) -> dict[str, Any]:
    timeout = timeout or TIMEOUT_SECONDS
    with tempfile.TemporaryDirectory(prefix="agent_eval_jstests_") as tmp:
        work = Path(tmp)
        for name, code in files.items():
            (work / name).write_text(code, encoding="utf-8")
        tests = sorted(n for n, c in files.items() if _is_js_test_file(c))
        (work / "_tests.json").write_text(json.dumps(tests), encoding="utf-8")
        (work / "_runner.cjs").write_text(_JS_RUNNER, encoding="utf-8")
        (work / "_shim_jest.mjs").write_text(_JS_SHIM_JEST, encoding="utf-8")
        (work / "_shim_node.mjs").write_text(_JS_SHIM_NODE, encoding="utf-8")
        ts_flag = (
            ["--experimental-strip-types"]
            if any(re.search(r"\.(?:c|m)?ts$", n) for n in files)
            else []
        )
        if mode == "docker":
            command = [
                "docker",
                "run",
                "--rm",
                "--network=none",
                "--cpus=1",
                "--memory=512m",
                "--pids-limit=128",
                "-v",
                f"{work}:/work:ro",
                "-w",
                "/work",
                NODE_IMAGE,
                "node",
                *ts_flag,
                "/work/_runner.cjs",
            ]
        else:
            command = [shutil.which("node") or "node", *ts_flag, str(work / "_runner.cjs")]
        try:
            proc = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=str(work),
                check=False,
                env={**os.environ, "NODE_OPTIONS": ""},
            )
        except subprocess.TimeoutExpired:
            return {"error": f"Test execution exceeded {timeout}s and was aborted"}
        except OSError as exc:
            return {"error": f"Could not start the test execution environment: {exc}"}
        last = (proc.stdout or "").strip().splitlines()[-1:] or [""]
        try:
            return cast("dict[str, Any]", json.loads(last[0]))
        except (json.JSONDecodeError, ValueError):
            return {
                "error": "Could not read the test execution result: "
                + (proc.stderr or proc.stdout or "")[-300:]
            }


# ES modules importing '@jest/globals'/'vitest' (Jest shape) or 'node:test' (Node shape) are
# routed to these — the two shapes give the test function a different argument meaning (Jest: a
# done callback; node:test: a context object), so they are kept separate.
_JS_SHIM_JEST = r"""
const h = globalThis.__agentEval;
export const describe = h.describe, it = h.it, test = h.test, expect = h.expect, jest = h.jest, vi = h.jest;
export const beforeAll = h.beforeAll, afterAll = h.afterAll, beforeEach = h.beforeEach, afterEach = h.afterEach;
export default h;
"""
_JS_SHIM_NODE = r"""
const n = globalThis.__agentEval.nodeTest;
export const test = n.test, it = n.it, describe = n.describe, suite = n.suite, mock = n.mock;
export const before = n.before, after = n.after, beforeEach = n.beforeEach, afterEach = n.afterEach;
export default n;
"""

_JS_RUNNER = r"""
"use strict";
// Minimal JavaScript test runner — accepts Jest shape (describe/it/test/expect/jest.fn) and
// Node's built-in node:test.
const fs = require("fs"), path = require("path"), util = require("util"), assert = require("assert");
const Module = require("module");
const { pathToFileURL } = require("url");
const DIR = __dirname;
const out = process.stdout.write.bind(process.stdout);
for (const k of ["log", "info", "warn", "error", "debug"]) {
  console[k] = (...a) => process.stderr.write(util.format(...a) + "\n");
}
const results = { total: 0, passed: 0, failures: [] };
const SKIP = Symbol("skip");
const TEST_TIMEOUT = 5000;

function newSuite(name) {
  return { name, items: [], beforeAll: [], afterAll: [], beforeEach: [], afterEach: [] };
}
let current = newSuite("");
let currentFile = "";

function register(kind, origin) {
  const fn = (name, opts, body) => {
    if (typeof opts === "function") { body = opts; opts = {}; }
    opts = opts || {};
    current.items.push({ kind, name: String(name), body, origin, skip: !!(opts.skip || opts.todo) || !body });
  };
  fn.skip = (name, a, b) => current.items.push({ kind, name: String(name), skip: true });
  fn.todo = fn.skip;
  fn.only = fn;
  fn.each = (table) => (name, body) => {
    for (const row of table) {
      const args = Array.isArray(row) ? row : [row];
      let i = 0;
      const title = String(name).replace(/%[sdifjop%]/g, (m) => m === "%%" ? "%" : util.format(m, args[i++]));
      fn(title, () => body(...args));
    }
  };
  return fn;
}

function describeFn(origin) {
  const d = (name, opts, body) => {
    if (typeof opts === "function") { body = opts; opts = {}; }
    const s = newSuite(String(name));
    s.skip = !!(opts && opts.skip);
    current.items.push({ kind: "suite", suite: s });
    const parent = current;
    current = s;
    try { if (body) body(); } finally { current = parent; }
  };
  d.skip = (name) => current.items.push({ kind: "suite", suite: Object.assign(newSuite(String(name)), { skip: true }) });
  d.only = d;
  d.each = (table) => (name, body) => { for (const row of table) d(util.format(name, ...(Array.isArray(row) ? row : [row])), () => body(...(Array.isArray(row) ? row : [row]))); };
  return d;
}

const hook = (key) => (body) => current[key].push(body);

// ---- expect ----
function fmt(v) { return util.inspect(v, { depth: 3, breakLength: 120 }); }
function looseEqual(a, b) {
  if (Object.is(a, b)) return true;
  if (typeof a !== "object" || typeof b !== "object" || a === null || b === null) return false;
  if (a instanceof Date && b instanceof Date) return a.getTime() === b.getTime();
  if (a instanceof Map || a instanceof Set || b instanceof Map || b instanceof Set) return util.isDeepStrictEqual(a, b);
  if (Array.isArray(a) !== Array.isArray(b)) return false;
  if (Array.isArray(a)) return a.length === b.length && a.every((x, i) => looseEqual(x, b[i]));
  const ka = Object.keys(a).filter((k) => a[k] !== undefined), kb = Object.keys(b).filter((k) => b[k] !== undefined);
  return ka.length === kb.length && ka.every((k) => Object.prototype.hasOwnProperty.call(b, k) && looseEqual(a[k], b[k]));
}
function matchObject(a, b) {
  if (typeof b !== "object" || b === null) return looseEqual(a, b);
  if (typeof a !== "object" || a === null) return false;
  if (Array.isArray(b)) return Array.isArray(a) && a.length === b.length && b.every((x, i) => matchObject(a[i], x));
  return Object.keys(b).every((k) => matchObject(a[k], b[k]));
}
function getPath(obj, p) {
  const parts = Array.isArray(p) ? p : String(p).replace(/\[(\w+)\]/g, ".$1").split(".");
  let cur = obj;
  for (const part of parts) {
    if (cur === null || cur === undefined || !(part in Object(cur))) return { found: false };
    cur = cur[part];
  }
  return { found: true, value: cur };
}
function thrownBy(actual) {
  if (typeof actual !== "function") return { threw: true, error: actual };
  try { actual(); } catch (e) { return { threw: true, error: e }; }
  return { threw: false };
}
function errorMatches(err, expected) {
  if (expected === undefined) return true;
  const msg = err && err.message !== undefined ? String(err.message) : String(err);
  if (typeof expected === "string") return msg.includes(expected);
  if (expected instanceof RegExp) return expected.test(msg);
  if (typeof expected === "function") return err instanceof expected;
  if (expected instanceof Error) return msg === expected.message;
  return false;
}
function isMock(f) { return typeof f === "function" && f._isMock; }

function expect(actual) {
  const make = (neg) => {
    const check = (ok, msg) => {
      if (neg ? ok : !ok) throw new assert.AssertionError({ message: (neg ? "(not) " : "") + msg });
    };
    const m = {
      toBe: (e) => check(Object.is(actual, e), `expected ${fmt(actual)} to be ${fmt(e)}`),
      toEqual: (e) => check(looseEqual(actual, e), `expected ${fmt(actual)} to equal ${fmt(e)}`),
      toStrictEqual: (e) => check(util.isDeepStrictEqual(actual, e), `expected ${fmt(actual)} to strictly equal ${fmt(e)}`),
      toBeTruthy: () => check(!!actual, `expected ${fmt(actual)} to be truthy`),
      toBeFalsy: () => check(!actual, `expected ${fmt(actual)} to be falsy`),
      toBeNull: () => check(actual === null, `expected ${fmt(actual)} to be null`),
      toBeUndefined: () => check(actual === undefined, `expected ${fmt(actual)} to be undefined`),
      toBeDefined: () => check(actual !== undefined, `expected value to be defined`),
      toBeNaN: () => check(Number.isNaN(actual), `expected ${fmt(actual)} to be NaN`),
      toBeGreaterThan: (n) => check(actual > n, `expected ${fmt(actual)} > ${fmt(n)}`),
      toBeGreaterThanOrEqual: (n) => check(actual >= n, `expected ${fmt(actual)} >= ${fmt(n)}`),
      toBeLessThan: (n) => check(actual < n, `expected ${fmt(actual)} < ${fmt(n)}`),
      toBeLessThanOrEqual: (n) => check(actual <= n, `expected ${fmt(actual)} <= ${fmt(n)}`),
      toBeCloseTo: (n, digits = 2) => check(Math.abs(actual - n) < Math.pow(10, -digits) / 2, `expected ${fmt(actual)} to be close to ${fmt(n)}`),
      toContain: (x) => check(typeof actual === "string" ? actual.includes(x) : Array.from(actual || []).includes(x), `expected ${fmt(actual)} to contain ${fmt(x)}`),
      toContainEqual: (x) => check(Array.from(actual || []).some((a) => looseEqual(a, x)), `expected ${fmt(actual)} to contain equal ${fmt(x)}`),
      toHaveLength: (n) => check(actual != null && actual.length === n, `expected length ${n}, got ${actual == null ? actual : actual.length}`),
      toHaveProperty: (p, ...v) => {
        const r = getPath(actual, p);
        check(r.found && (v.length === 0 || looseEqual(r.value, v[0])), `expected property ${fmt(p)}${v.length ? " = " + fmt(v[0]) : ""}`);
      },
      toMatch: (re) => check(typeof actual === "string" && (typeof re === "string" ? actual.includes(re) : re.test(actual)), `expected ${fmt(actual)} to match ${fmt(re)}`),
      toMatchObject: (o) => check(matchObject(actual, o), `expected ${fmt(actual)} to match object ${fmt(o)}`),
      toBeInstanceOf: (C) => check(actual instanceof C, `expected instance of ${C && C.name}`),
      toThrow: (e) => {
        const r = thrownBy(actual);
        check(r.threw && errorMatches(r.error, e), r.threw ? `thrown ${fmt(r.error && r.error.message)} does not match ${fmt(e)}` : "expected function to throw");
      },
      toHaveBeenCalled: () => check(isMock(actual) && actual.mock.calls.length > 0, "expected mock to have been called"),
      toHaveBeenCalledTimes: (n) => check(isMock(actual) && actual.mock.calls.length === n, `expected ${n} calls, got ${isMock(actual) ? actual.mock.calls.length : "not a mock"}`),
      toHaveBeenCalledWith: (...args) => check(isMock(actual) && actual.mock.calls.some((c) => looseEqual(c, args)), `expected call with ${fmt(args)}`),
      toHaveBeenLastCalledWith: (...args) => check(isMock(actual) && looseEqual(actual.mock.calls[actual.mock.calls.length - 1], args), `expected last call with ${fmt(args)}`),
      toHaveReturnedWith: (v) => check(isMock(actual) && actual.mock.results.some((r) => r.type === "return" && looseEqual(r.value, v)), `expected return ${fmt(v)}`),
    };
    m.toThrowError = m.toThrow;
    m.toBeCalled = m.toHaveBeenCalled;
    m.toBeCalledWith = m.toHaveBeenCalledWith;
    m.toBeCalledTimes = m.toHaveBeenCalledTimes;
    return m;
  };
  const pos = make(false);
  pos.not = make(true);
  const later = (settle) => {
    const build = (neg) => new Proxy({}, {
      get: (_, k) => k === "not" ? build(true) : (...a) => settle().then((v) => { const e = expect(v); return (neg ? e.not : e)[k](...a); }),
    });
    return build(false);
  };
  pos.resolves = later(() => Promise.resolve(actual));
  pos.rejects = later(() => Promise.resolve(actual).then(
    (v) => { throw new assert.AssertionError({ message: `expected promise to reject, resolved ${fmt(v)}` }); },
    (e) => e));
  return pos;
}
expect.any = (C) => ({ asymmetric: true, C });

// ---- mocks ----
function jestFn(impl) {
  const f = function (...args) {
    f.mock.calls.push(args);
    f.mock.instances.push(this);
    const use = f._once.length ? f._once.shift() : (f._impl || (() => undefined));
    try {
      const r = use.apply(this, args);
      f.mock.results.push({ type: "return", value: r });
      return r;
    } catch (e) {
      f.mock.results.push({ type: "throw", value: e });
      throw e;
    }
  };
  f._isMock = true;
  f._impl = impl;
  f._once = [];
  f.mock = { calls: [], instances: [], results: [] };
  f.mockReturnValue = (v) => { f._impl = () => v; return f; };
  f.mockReturnValueOnce = (v) => { f._once.push(() => v); return f; };
  f.mockImplementation = (i) => { f._impl = i; return f; };
  f.mockImplementationOnce = (i) => { f._once.push(i); return f; };
  f.mockResolvedValue = (v) => { f._impl = () => Promise.resolve(v); return f; };
  f.mockResolvedValueOnce = (v) => { f._once.push(() => Promise.resolve(v)); return f; };
  f.mockRejectedValue = (v) => { f._impl = () => Promise.reject(v); return f; };
  f.mockRejectedValueOnce = (v) => { f._once.push(() => Promise.reject(v)); return f; };
  f.mockClear = () => { f.mock.calls = []; f.mock.instances = []; f.mock.results = []; return f; };
  f.mockReset = () => { f.mockClear(); f._impl = undefined; f._once = []; return f; };
  f.mockName = () => f;
  return f;
}
const unsupported = (name) => () => { throw new Error("not supported by this runner: " + name); };
const jest = {
  fn: jestFn,
  spyOn(obj, name) {
    const orig = obj[name];
    const m = jestFn(function (...a) { return orig.apply(this, a); });
    m.mockRestore = () => { obj[name] = orig; };
    obj[name] = m;
    return m;
  },
  clearAllMocks() {}, resetAllMocks() {}, restoreAllMocks() {},
  useFakeTimers: unsupported("jest.useFakeTimers"), mock: unsupported("jest.mock (module replacement)"),
};
const nodeMock = {
  fn(impl = () => undefined) {
    const calls = [];
    const f = function (...args) {
      let result, error;
      try { result = impl.apply(this, args); } catch (e) { error = e; }
      calls.push({ arguments: args, result, error, this: this });
      if (error) throw error;
      return result;
    };
    f.mock = { calls, callCount: () => calls.length, mockImplementation: (n) => { impl = n; }, resetCalls: () => { calls.length = 0; } };
    return f;
  },
  method(obj, name, impl) {
    const orig = obj[name];
    const f = nodeMock.fn(impl || orig);
    f.mock.restore = () => { obj[name] = orig; };
    obj[name] = f;
    return f;
  },
  restoreAll() {}, reset() {}, timers: { enable: unsupported("mock.timers") },
};

const H = {
  describe: describeFn("jest"), it: register("test", "jest"), test: register("test", "jest"),
  beforeAll: hook("beforeAll"), afterAll: hook("afterAll"), beforeEach: hook("beforeEach"), afterEach: hook("afterEach"),
  expect, jest, nodeMock,
};
const nodeTest = register("test", "node");
nodeTest.test = nodeTest;
nodeTest.describe = describeFn("node");
nodeTest.it = register("test", "node");
nodeTest.suite = nodeTest.describe;
nodeTest.before = H.beforeAll; nodeTest.after = H.afterAll;
nodeTest.beforeEach = H.beforeEach; nodeTest.afterEach = H.afterEach;
nodeTest.mock = nodeMock;
globalThis.__agentEval = Object.assign({}, H, { nodeTest });
Object.assign(globalThis, { describe: H.describe, it: H.it, test: H.test, expect, jest, vi: jest,
  beforeAll: H.beforeAll, afterAll: H.afterAll, beforeEach: H.beforeEach, afterEach: H.afterEach });
const origLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (request === "node:test" || request === "test") return nodeTest;
  if (request === "@jest/globals" || request === "vitest") return Object.assign({}, H, { vi: jest });
  return origLoad.apply(this, arguments);
};
if (typeof Module.register === "function") {
  const map = {
    "node:test": pathToFileURL(path.join(DIR, "_shim_node.mjs")).href,
    "@jest/globals": pathToFileURL(path.join(DIR, "_shim_jest.mjs")).href,
  };
  map["test"] = map["node:test"];
  map["vitest"] = map["@jest/globals"];
  const hooks = `const M=${JSON.stringify(map)};export async function resolve(s,c,n){if(M[s])return{url:M[s],shortCircuit:true};return n(s,c);}`;
  Module.register("data:text/javascript," + encodeURIComponent(hooks));
}

function withTimeout(p, ms, label) {
  let timer;
  return Promise.race([p, new Promise((_, rej) => { timer = setTimeout(() => rej(new Error(`${label} timed out (${ms}ms)`)), ms); })])
    .finally(() => clearTimeout(timer));
}
function invoke(body, origin, ctx) {
  const wantsDone = origin === "node" ? body.length >= 2 : body.length >= 1;
  if (!wantsDone) return Promise.resolve().then(() => body(ctx));
  return new Promise((resolve, reject) => {
    const done = (err) => (err ? reject(err instanceof Error ? err : new Error(String(err))) : resolve());
    done.fail = (m) => reject(new Error(m));
    try { origin === "node" ? body(ctx, done) : body(done); } catch (e) { reject(e); }
  });
}
function errText(e) {
  const t = e && e.name ? `${e.name}: ${e.message}` : String(e);
  return t.slice(0, 300);
}
async function runTest(title, body, origin, chain) {
  results.total += 1;
  const subtests = [];
  const ctx = {
    name: title, signal: undefined, assert, mock: nodeMock,
    skip() { throw SKIP; }, todo() { throw SKIP; }, diagnostic() {}, plan() {},
    test: (n, o, b) => { if (typeof o === "function") { b = o; } const p = runTest(`${title} > ${n}`, b, "node", chain); subtests.push(p); return p; },
  };
  try {
    for (const s of chain) for (const h of s.beforeEach) await withTimeout(invoke(h, "jest", ctx), TEST_TIMEOUT, "beforeEach");
    await withTimeout(invoke(body, origin, ctx), TEST_TIMEOUT, "test");
    await Promise.all(subtests);
    for (const s of [...chain].reverse()) for (const h of s.afterEach) await withTimeout(invoke(h, "jest", ctx), TEST_TIMEOUT, "afterEach");
    results.passed += 1;
  } catch (e) {
    if (e === SKIP) { results.total -= 1; return; }
    results.failures.push({ test: `${currentFile}::${title}`, error: errText(e) });
  }
}
async function runSuite(s, prefix, chain) {
  if (s.skip) return;
  const here = [...chain, s];
  try {
    for (const h of s.beforeAll) await withTimeout(invoke(h, "jest", {}), TEST_TIMEOUT, "beforeAll");
  } catch (e) {
    results.total += 1;
    results.failures.push({ test: `${currentFile}::${prefix || "(root)"} beforeAll`, error: errText(e) });
    return;
  }
  for (const item of s.items) {
    if (item.kind === "suite") {
      await runSuite(item.suite, prefix ? `${prefix} > ${item.suite.name}` : item.suite.name, here);
    } else if (!item.skip) {
      await runTest(prefix ? `${prefix} > ${item.name}` : item.name, item.body, item.origin, here);
    }
  }
  try { for (const h of s.afterAll) await invoke(h, "jest", {}); } catch (e) { /* cleanup failures are not counted */ }
}

process.on("unhandledRejection", () => {});
(async () => {
  const files = JSON.parse(fs.readFileSync(path.join(DIR, "_tests.json"), "utf8"));
  for (const f of files) {
    currentFile = f;
    current = newSuite("");
    const root = current;
    try {
      await import(pathToFileURL(path.join(DIR, f)).href);
    } catch (e) {
      // TypeScript-only syntax that type-stripping alone cannot run (enum, namespace, ...) —
      // not a failure, reported as not_measured instead.
      if (e && (e.code === "ERR_UNSUPPORTED_TYPESCRIPT_SYNTAX" || e.code === "ERR_INVALID_TYPESCRIPT_SYNTAX")) {
        results.unsupported_ts = (results.unsupported_ts || []).concat([f]);
        continue;
      }
      results.total += 1;
      const where = String((e && e.stack) || "").split("\n").find((l) => l.includes(DIR));
      const loc = where ? where.replace(/^.*?([^\/\\]+:\d+).*$/, "$1") : "";
      let line = "";
      const m = loc.match(/^(.+):(\d+)$/);
      if (m) { try { line = fs.readFileSync(path.join(DIR, m[1]), "utf8").split("\n")[Number(m[2]) - 1].trim().slice(0, 80); } catch (_) {} }
      results.failures.push({ test: f, error: ("import failed: " + errText(e) + (loc ? ` (${loc}${line ? ": " + line : ""})` : "")).slice(0, 300) });
      continue;
    }
    await runSuite(root, "", []);
  }
  out(JSON.stringify(results) + "\n", () => process.exit(0));
})();
"""
