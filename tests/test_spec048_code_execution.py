# ruff: noqa: E501 — fixtures embed literal source snippets; splitting them would hurt readability.
"""SPEC-048 — actually running a deliverable's embedded Python/JavaScript tests."""

from __future__ import annotations

import shutil
import subprocess

import pytest

from agent_evaluator import code_execution as ce

_HAS_NODE = shutil.which("node") is not None


# ---------------------------------------------------------------- extract_files (Python)


def test_extract_files_uses_first_line_filename_comment():
    content = "```python\n# add.py\ndef add(a, b):\n    return a + b\n```"
    files = ce.extract_files(content)
    assert files == {"add.py": "# add.py\ndef add(a, b):\n    return a + b\n"}


def test_extract_files_uses_filename_mentioned_before_the_block():
    content = "Here is helper.py:\n```python\ndef f():\n    pass\n```"
    files = ce.extract_files(content)
    assert "helper.py" in files


def test_extract_files_names_a_test_file_by_test_hint():
    content = "```python\ndef test_ok():\n    assert True\n```"
    files = ce.extract_files(content)
    assert any(n.startswith("test_generated_") for n in files)


def test_extract_files_names_unnamed_module_from_test_import():
    content = (
        "```python\ndef add(a, b):\n    return a + b\n```\n"
        "```python\nfrom add import add\ndef test_add():\n    assert add(1, 1) == 2\n```"
    )
    files = ce.extract_files(content)
    assert "add.py" in files


def test_extract_files_caps_at_max_files():
    blocks = "\n".join(f"```python\nx{i} = {i}\n```" for i in range(ce._MAX_FILES + 5))
    files = ce.extract_files(blocks)
    assert len(files) == ce._MAX_FILES


def test_has_tests_true_for_pytest_style_file():
    files = {"test_x.py": "def test_ok():\n    assert True\n"}
    assert ce.has_tests(files) is True


def test_has_tests_false_without_a_test_file():
    files = {"module.py": "def f():\n    pass\n"}
    assert ce.has_tests(files) is False


# ---------------------------------------------------------------- isolation gating


def test_isolation_is_docker_when_docker_available(monkeypatch):
    monkeypatch.setattr(
        ce.shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None
    )
    assert ce._isolation() == "docker"


def test_isolation_is_none_by_default_without_docker(monkeypatch):
    monkeypatch.setattr(ce.shutil, "which", lambda name: None)
    monkeypatch.delenv(ce.ALLOW_LOCAL_EXEC_ENV, raising=False)
    assert ce._isolation() is None


def test_isolation_is_local_when_explicitly_allowed(monkeypatch):
    monkeypatch.setattr(ce.shutil, "which", lambda name: None)
    assert ce._isolation(allow_local_exec=True) == "local"


def test_isolation_is_local_via_env_var(monkeypatch):
    monkeypatch.setattr(ce.shutil, "which", lambda name: None)
    monkeypatch.setenv(ce.ALLOW_LOCAL_EXEC_ENV, "1")
    assert ce._isolation() == "local"


def test_explicit_allow_local_exec_false_overrides_env_var(monkeypatch):
    monkeypatch.setattr(ce.shutil, "which", lambda name: None)
    monkeypatch.setenv(ce.ALLOW_LOCAL_EXEC_ENV, "1")
    assert ce._isolation(allow_local_exec=False) is None


# ---------------------------------------------------------------- compute_test_execution: safe defaults


def test_no_tests_is_not_measured_and_never_executes(monkeypatch):
    monkeypatch.setattr(ce, "run_tests", lambda *a, **k: pytest.fail("must not execute"))
    result = ce.compute_test_execution("just prose, no code at all")
    assert result == {
        "score": None,
        "status": "not_measured",
        "passed": True,
        "not_measured": True,
        "reason": "No tests (Python/JavaScript/TypeScript) to execute",
    }


def test_default_never_executes_without_docker_or_opt_in(monkeypatch):
    monkeypatch.setattr(ce.shutil, "which", lambda name: None)
    monkeypatch.delenv(ce.ALLOW_LOCAL_EXEC_ENV, raising=False)
    monkeypatch.setattr(ce, "run_tests", lambda *a, **k: pytest.fail("must not execute"))
    content = "```python\ndef test_x():\n    assert 1 == 1\n```"
    result = ce.compute_test_execution(content)
    assert result["not_measured"] is True
    assert result["score"] is None
    assert "Docker" in result["reason"]


# ---------------------------------------------------------------- compute_test_execution: real local execution


def test_local_python_execution_reports_pass_and_fail(monkeypatch):
    # Docker가 PATH에 있으면 _isolation()이 allow_local_exec=True보다 그걸 우선시해 "local"이 아닌
    # "docker"를 반환한다(CI 러너엔 Docker가 기본 설치돼 있어 이 테스트가 그 환경에서만 실패했다) —
    # 여기서 검증하려는 건 로컬 실행 경로 자체이므로 Docker가 없다고 가정한다.
    monkeypatch.setattr(ce.shutil, "which", lambda name: None)
    content = (
        "add.py:\n```python\ndef add(a, b):\n    return a + b\n```\n\n"
        "test_add.py:\n```python\n"
        "from add import add\n"
        "def test_add_ok():\n    assert add(2, 3) == 5\n"
        "def test_add_wrong():\n    assert add(2, 2) == 5\n"
        "```"
    )
    result = ce.compute_test_execution(content, allow_local_exec=True)
    assert result["not_measured"] is False
    assert result["isolation"] == "local"
    assert result["languages"]["python"] == {"total": 2, "passed": 1}
    assert result["status"] == "fail"
    assert result["score"] == 0.5
    assert result["failures"][0]["test"] == "test_add.py::test_add_wrong"


def test_local_python_execution_all_pass():
    content = "test_math.py:\n```python\ndef test_ok():\n    assert 1 + 1 == 2\n```"
    result = ce.compute_test_execution(content, allow_local_exec=True)
    assert result["status"] == "pass"
    assert result["score"] == 1.0
    assert result["passed"] is True


def test_local_python_import_error_is_reported_as_a_failure():
    content = "test_bad.py:\n```python\nimport nonexistent_module_xyz\ndef test_ok():\n    assert True\n```"
    result = ce.compute_test_execution(content, allow_local_exec=True)
    assert result["status"] == "fail"
    assert "import failed" in result["failures"][0]["error"]


def test_mini_pytest_raises_and_parametrize_are_supported():
    content = (
        "test_feat.py:\n```python\n"
        "import pytest\n"
        "def divide(a, b):\n"
        "    if b == 0:\n        raise ValueError('nope')\n"
        "    return a / b\n"
        "def test_raises():\n"
        "    with pytest.raises(ValueError):\n        divide(1, 0)\n"
        "@pytest.mark.parametrize('a,b,expected', [(4, 2, 2), (9, 3, 3)])\n"
        "def test_divide(a, b, expected):\n    assert divide(a, b) == expected\n"
        "```"
    )
    result = ce.compute_test_execution(content, allow_local_exec=True)
    assert result["status"] == "pass"
    assert result["languages"]["python"]["total"] == 3


@pytest.mark.skipif(not _HAS_NODE, reason="node is not installed")
def test_local_javascript_execution_reports_pass_and_fail():
    content = (
        "math.js:\n```javascript\nfunction add(a, b) { return a + b; }\nmodule.exports = { add };\n```\n\n"
        "math.test.js:\n```javascript\n"
        'const { add } = require("./math");\n'
        'describe("add", () => {\n'
        '  it("works", () => { expect(add(2, 3)).toBe(5); });\n'
        '  it("is wrong on purpose", () => { expect(add(2, 2)).toBe(5); });\n'
        "});\n```"
    )
    result = ce.compute_test_execution(content, allow_local_exec=True)
    assert result["languages"]["node"] == {"total": 2, "passed": 1}
    assert result["status"] == "fail"
    assert "is wrong on purpose" in result["failures"][0]["test"]


@pytest.mark.skipif(not _HAS_NODE, reason="node is not installed")
def test_local_javascript_all_pass():
    content = (
        "sum.test.js:\n```javascript\n"
        'describe("sum", () => { it("adds", () => { expect(1 + 1).toBe(2); }); });\n```'
    )
    result = ce.compute_test_execution(content, allow_local_exec=True)
    assert result["status"] == "pass"
    assert result["languages"]["node"]["passed"] == 1


def test_node_missing_marks_that_language_not_measured_without_failing_the_run(monkeypatch):
    monkeypatch.setattr(
        ce.shutil, "which", lambda name: None if name == "node" else "/usr/bin/docker-stub"
    )
    content = (
        "test_ok.py:\n```python\ndef test_ok():\n    assert True\n```\n\n"
        'app.test.js:\n```javascript\ndescribe("x", () => { it("y", () => { expect(1).toBe(1); }); });\n```'
    )
    monkeypatch.setattr(ce, "_isolation", lambda allow_local_exec=None: "local")
    result = ce.compute_test_execution(content, allow_local_exec=True)
    assert result["languages"]["node"]["not_measured"] is True
    assert result["languages"]["python"] == {"total": 1, "passed": 1}


# ---------------------------------------------------------------- extract_js_files


def test_extract_js_files_assigns_mjs_extension_for_esm_syntax():
    content = "```javascript\nexport function add(a, b) { return a + b; }\n```"
    files = ce.extract_js_files(content)
    assert any(name.endswith(".mjs") for name in files)


def test_extract_js_files_assigns_plain_js_for_commonjs():
    content = "```javascript\nmodule.exports = { add: (a, b) => a + b };\n```"
    files = ce.extract_js_files(content)
    assert any(name.endswith(".js") and not name.endswith(".mjs") for name in files)


def test_extract_js_files_excludes_jsx_and_tsx():
    content = "```javascript\n// component.jsx\nconst x = <div />;\n```"
    files = ce.extract_js_files(content)
    assert files == {}


def test_extract_js_files_rewrites_relative_import_to_flattened_name():
    content = (
        "// math.js\n```javascript\nmodule.exports = { add: (a, b) => a + b };\n```\n\n"
        '// math.test.js\n```javascript\nconst { add } = require("../src/math.js");\n'
        'test("x", () => {});\n```'
    )
    files = ce.extract_js_files(content)
    test_file = next(code for name, code in files.items() if "test" in name)
    assert 'require("./math.js")' in test_file


def test_has_js_tests_true_and_false():
    assert ce.has_js_tests({"a.test.js": 'test("x", () => {});'}) is True
    assert ce.has_js_tests({"a.js": "const x = 1;"}) is False


def test_node_supports_typescript_parses_version(monkeypatch):
    def fake_run(args, **kwargs):
        return subprocess.CompletedProcess(args, 0, stdout="v22.6.0\n", stderr="")

    monkeypatch.setattr(ce.shutil, "which", lambda name: "/usr/bin/node")
    monkeypatch.setattr(ce.subprocess, "run", fake_run)
    assert ce.node_supports_typescript() is True


def test_node_supports_typescript_false_for_old_version(monkeypatch):
    def fake_run(args, **kwargs):
        return subprocess.CompletedProcess(args, 0, stdout="v18.0.0\n", stderr="")

    monkeypatch.setattr(ce.shutil, "which", lambda name: "/usr/bin/node")
    monkeypatch.setattr(ce.subprocess, "run", fake_run)
    assert ce.node_supports_typescript() is False


def test_node_supports_typescript_false_when_node_missing(monkeypatch):
    monkeypatch.setattr(ce.shutil, "which", lambda name: None)
    assert ce.node_supports_typescript() is False


# ---------------------------------------------------------------- run_tests/run_js_tests error paths


def test_run_tests_reports_timeout(monkeypatch):
    def fake_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="x", timeout=1)

    monkeypatch.setattr(ce.subprocess, "run", fake_run)
    result = ce.run_tests({"test_x.py": "def test_ok():\n    assert True\n"}, "local", timeout=1)
    assert "exceeded" in result["error"]


def test_run_tests_reports_os_error(monkeypatch):
    def fake_run(*args, **kwargs):
        raise OSError("no such interpreter")

    monkeypatch.setattr(ce.subprocess, "run", fake_run)
    result = ce.run_tests({"test_x.py": "def test_ok():\n    assert True\n"}, "local")
    assert "Could not start" in result["error"]


def test_run_tests_reports_unparseable_output(monkeypatch):
    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(args, 0, stdout="not json", stderr="")

    monkeypatch.setattr(ce.subprocess, "run", fake_run)
    result = ce.run_tests({"test_x.py": "def test_ok():\n    assert True\n"}, "local")
    assert "Could not read" in result["error"]


def test_run_js_tests_reports_timeout(monkeypatch):
    def fake_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="x", timeout=1)

    monkeypatch.setattr(ce.subprocess, "run", fake_run)
    result = ce.run_js_tests({"a.test.js": 'test("x", () => {});'}, "local", timeout=1)
    assert "exceeded" in result["error"]
