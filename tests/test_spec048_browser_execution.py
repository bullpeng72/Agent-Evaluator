# ruff: noqa: E501 — fixtures embed literal HTML snippets; splitting them would hurt readability.
"""SPEC-048 — actually opening a deliverable's HTML document in a real browser."""

from __future__ import annotations

import subprocess

import pytest

from agent_evaluator import browser_execution as be

_HAS_BROWSER = be.playwright_installed()


# ---------------------------------------------------------------- find_html_document / looks_like_game


def test_find_html_document_picks_the_longest_candidate():
    content = (
        "<html><body>short</body></html>\n"
        "and also:\n"
        "<!DOCTYPE html><html><body><h1>the real one</h1><p>more content here</p></body></html>"
    )
    doc = be.find_html_document(content)
    assert doc is not None
    assert "the real one" in doc


def test_find_html_document_none_without_a_document():
    assert be.find_html_document("just prose, no markup") is None


def test_looks_like_game_true_for_animated_canvas_with_input():
    html = "<canvas></canvas><script>requestAnimationFrame(x); addEventListener('keydown', y);</script>"
    assert be.looks_like_game(html) is True


def test_looks_like_game_false_without_keyboard_or_mouse_input():
    html = "<canvas></canvas><script>requestAnimationFrame(x);</script>"
    assert be.looks_like_game(html) is False


def test_looks_like_game_false_without_canvas():
    html = "<script>requestAnimationFrame(x); addEventListener('keydown', y);</script>"
    assert be.looks_like_game(html) is False


# ---------------------------------------------------------------- compute_browser_execution: safe defaults


def test_no_html_document_is_not_measured_and_never_executes(monkeypatch):
    monkeypatch.setattr(be, "run_in_browser", lambda *a, **k: pytest.fail("must not execute"))
    result = be.compute_browser_execution("just prose, no HTML here")
    assert result == {
        "score": None,
        "status": "not_measured",
        "passed": True,
        "not_measured": True,
        "reason": "No HTML document to run",
    }


def test_playwright_not_installed_is_not_measured(monkeypatch):
    monkeypatch.setattr(be, "playwright_installed", lambda: False)
    monkeypatch.setattr(be, "run_in_browser", lambda *a, **k: pytest.fail("must not execute"))
    content = "```html\n<!DOCTYPE html><html><body>hi</body></html>\n```"
    result = be.compute_browser_execution(content)
    assert result["not_measured"] is True
    assert "Playwright" in result["reason"]


def test_sandbox_unavailable_without_opt_in_is_not_measured(monkeypatch):
    monkeypatch.setattr(
        be,
        "run_in_browser",
        lambda *a, **k: {"unavailable": "Cannot enable the browser sandbox in this environment"},
    )
    content = "```html\n<!DOCTYPE html><html><body>hi</body></html>\n```"
    result = be.compute_browser_execution(content)
    assert result["not_measured"] is True
    assert result["score"] is None


def test_browser_error_is_a_fail_not_a_not_measured(monkeypatch):
    # compute_browser_execution()은 run_in_browser를 부르기 전에 playwright_installed()부터
    # 확인한다 — CI 러너엔 Playwright가 없어 그걸 mock 안 하면 not_measured로 먼저 빠져버린다.
    monkeypatch.setattr(be, "playwright_installed", lambda: True)
    monkeypatch.setattr(
        be, "run_in_browser", lambda *a, **k: {"error": "Browser execution exceeded 45s"}
    )
    content = "```html\n<!DOCTYPE html><html><body>hi</body></html>\n```"
    result = be.compute_browser_execution(content)
    assert result == {
        "score": 0.0,
        "status": "fail",
        "passed": False,
        "not_measured": False,
        "reason": "Browser execution exceeded 45s",
    }


def test_load_errors_and_blocked_requests_produce_a_combined_reason(monkeypatch):
    monkeypatch.setattr(be, "playwright_installed", lambda: True)
    monkeypatch.setattr(
        be,
        "run_in_browser",
        lambda *a, **k: {
            "sandbox": True,
            "page_errors": ["x is not defined"],
            "click_errors": [],
            "console_errors": [],
            "blocked_requests": ["https://example.com/a.js"],
            "clicked": 0,
            "text_chars": 0,
            "blank": True,
        },
    )
    content = "```html\n<!DOCTYPE html><html><body>hi</body></html>\n```"
    result = be.compute_browser_execution(content)
    assert result["passed"] is False
    assert "script error" in result["reason"]
    assert "blocked" in result["reason"]
    assert result["blocked_count"] == 1


# ---------------------------------------------------------------- run_in_browser error paths


def test_run_in_browser_reports_timeout(monkeypatch):
    class FakeProc:
        def communicate(self, timeout: float = 1.0) -> tuple[str, str]:
            raise subprocess.TimeoutExpired(cmd="x", timeout=timeout)

        pid = 12345

    monkeypatch.setattr(be.subprocess, "Popen", lambda *a, **k: FakeProc())
    monkeypatch.setattr(be, "_kill_group", lambda proc: None)
    result = be.run_in_browser("<html></html>", timeout=1)
    assert "exceeded" in result["error"]


def test_run_in_browser_reports_os_error(monkeypatch):
    def fake_popen(*a, **k):
        raise OSError("no python")

    monkeypatch.setattr(be.subprocess, "Popen", fake_popen)
    result = be.run_in_browser("<html></html>")
    assert "Could not start" in result["unavailable"]


def test_run_in_browser_reports_unparseable_output(monkeypatch):
    class FakeProc:
        def communicate(self, timeout=None):
            return "not json", ""

        pid = 1

    monkeypatch.setattr(be.subprocess, "Popen", lambda *a, **k: FakeProc())
    result = be.run_in_browser("<html></html>")
    assert "Could not read" in result["error"]


# ---------------------------------------------------------------- real Chromium (slow — only if available)


@pytest.mark.skipif(not _HAS_BROWSER, reason="Playwright is not installed")
def test_real_browser_detects_a_load_time_script_error():
    content = (
        "```html\n<!DOCTYPE html><html><body><script>undefinedFn();</script></body></html>\n```"
    )
    result = be.compute_browser_execution(content)
    if result.get("not_measured"):
        pytest.skip(result.get("reason", "browser not available in this environment"))
    assert result["status"] == "fail"
    assert any("not defined" in e for e in result["errors"])


@pytest.mark.skipif(not _HAS_BROWSER, reason="Playwright is not installed")
def test_real_browser_passes_a_working_page_with_a_working_button():
    content = (
        "```html\n<!DOCTYPE html><html><body><h1>hi</h1>"
        '<button id="b">go</button>'
        "<script>document.getElementById('b').addEventListener('click', "
        "() => { document.title = 'clicked'; });</script>"
        "</body></html>\n```"
    )
    result = be.compute_browser_execution(content)
    if result.get("not_measured"):
        pytest.skip(result.get("reason", "browser not available in this environment"))
    assert result["status"] == "pass"
    assert result["clicked"] == 1


@pytest.mark.skipif(not _HAS_BROWSER, reason="Playwright is not installed")
def test_real_browser_flags_a_blank_page():
    content = "```html\n<!DOCTYPE html><html><body></body></html>\n```"
    result = be.compute_browser_execution(content)
    if result.get("not_measured"):
        pytest.skip(result.get("reason", "browser not available in this environment"))
    assert result["status"] == "fail"
    assert "Nothing was rendered" in result["reason"]
