# ruff: noqa: E501 — the runner source below is shipped verbatim to a subprocess; splitting its
# lines would make it harder to diff against the ported original.
"""
agent_evaluator.browser_execution
====================================
v1.5.1 (SPEC-048) — actually open a deliverable's HTML document in a real browser.

Ported from a production platform where a syntax-only check ("there is a complete HTML document
and its script parses") let through pages that threw a ``TypeError`` the instant they opened, or
rendered nothing, or broke the moment a button was clicked — gaps only a human opening the page
by hand used to catch. This module opens the page in headless Chromium (Playwright) and records:

- script errors thrown while loading (uncaught exceptions) and console errors
- whether anything was actually rendered (text, image, canvas, svg)
- new errors from clicking each visible button in turn (up to :data:`MAX_CLICKS`, no text input)

**Isolation** (same security boundary as :mod:`agent_evaluator.code_execution` — do not weaken):
an AI-written script is treated the way a browser treats any unfamiliar page it has never seen —
the Chromium sandbox is kept on, the document is injected directly into ``about:blank`` (never a
file:// or http:// URL, so it cannot read local files), and every network request is blocked
(the deliverable's own instructions already forbid referencing external resources; blocked
requests are reported back so a human can tell if an error was actually caused by the block).
If this environment cannot run the Chromium sandbox (e.g. a root-run Linux container) nothing
runs by default — the same ``allow_local_exec`` / ``AGENT_EVALUATOR_ALLOW_LOCAL_CODE_EXEC``
opt-in as the code-execution module applies (sandbox-off is a materially weaker guarantee, never
the default). The browser itself always runs in its own subprocess, under a timeout.

Playwright and its Chromium binary are an optional dependency (``pip install
"agent-evaluator[e2e]"`` then ``python -m playwright install chromium``); when either is missing
this reports ``not_measured`` with the install hint, never a failure. Never changes a Gate score
on its own — exactly like :mod:`agent_evaluator.code_execution`, a caller attaches the result to
``task.extra`` (or a Gate's ``gate_ids``) on their own terms.

**Scope note**: interactive game-style pages (a canvas animating via ``requestAnimationFrame``
that also listens for keyboard/mouse input) are detected by :func:`looks_like_game` but not yet
driven — actually playing one (pressing keys, watching for a frozen frame) is deliberately left
for a follow-up; this version only loads the page and clicks visible buttons.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, cast

TIMEOUT_SECONDS = 45
MAX_CLICKS = 10
ALLOW_LOCAL_EXEC_ENV = "AGENT_EVALUATOR_ALLOW_LOCAL_CODE_EXEC"
_INSTALL_HINT = 'pip install "agent-evaluator[e2e]"; then: python -m playwright install chromium'

# A complete HTML document embedded in the deliverable.
HTML_DOC_RE = re.compile(r"<!DOCTYPE html>.*?</html>|<html\b.*?</html>", re.DOTALL | re.IGNORECASE)
_GAME_INPUT_RE = re.compile(r"keydown|keyup|mousemove|pointermove|touchmove")


def looks_like_game(html: str) -> bool:
    """Whether this is a continuously-redrawing canvas that also takes keyboard/mouse input
    (reserved for a future interactive-play check — see the module docstring's Scope note)."""
    low = (html or "").lower()
    return "<canvas" in low and "requestanimationframe" in low and bool(_GAME_INPUT_RE.search(low))


def find_html_document(content: str) -> str | None:
    docs = HTML_DOC_RE.findall(content or "")
    return max(docs, key=len) if docs else None


def playwright_installed() -> bool:
    return importlib.util.find_spec("playwright") is not None


def _not_measured(reason: str) -> dict[str, Any]:
    return {
        "score": None,
        "status": "not_measured",
        "passed": True,
        "not_measured": True,
        "reason": reason,
    }


def compute_browser_execution(
    content: str, *, allow_local_exec: bool | None = None
) -> dict[str, Any]:
    """Gate-shaped result of actually opening a deliverable's HTML document in a browser.

    ``not_measured`` when there is no complete HTML document, Playwright/Chromium is not
    installed, or (sandbox unavailable) local execution was not explicitly allowed.
    """
    doc = find_html_document(content)
    if doc is None:
        return _not_measured("No HTML document to run")
    if not playwright_installed():
        return _not_measured(
            "Browser execution tool (Playwright) is not installed — " + _INSTALL_HINT
        )
    report = run_in_browser(doc, allow_local_exec=allow_local_exec)
    if report.get("unavailable"):
        return _not_measured(report["unavailable"])
    if report.get("error"):
        return {
            "score": 0.0,
            "status": "fail",
            "passed": False,
            "not_measured": False,
            "reason": report["error"],
        }
    reasons: list[str] = []
    load_errors, click_errors = report.get("page_errors", []), report.get("click_errors", [])
    if load_errors:
        reasons.append(f"{len(load_errors)} script error(s) while loading")
    if click_errors:
        reasons.append(f"{len(click_errors)} script error(s) after clicking a button")
    if report.get("blank"):
        reasons.append("Nothing was rendered on the page")
    blocked = report.get("blocked_requests", [])
    if reasons and blocked:
        reasons.append(
            f"ran with {len(blocked)} external request(s) blocked — an error may be caused by that"
        )
    passed = not (load_errors or click_errors or report.get("blank"))
    return {
        "score": 1.0 if passed else 0.0,
        "status": "pass" if passed else "fail",
        "passed": passed,
        "not_measured": False,
        "isolation": "chromium-sandbox" if report.get("sandbox") else "chromium",
        "errors": (load_errors + click_errors)[:5],
        "console_errors": report.get("console_errors", [])[:5],
        "blocked_requests": blocked[:5],
        "blocked_count": len(blocked),
        "clicked": report.get("clicked", 0),
        "text_chars": report.get("text_chars", 0),
        "reason": "; ".join(reasons),
    }


def run_in_browser(
    html: str, *, timeout: int | None = None, allow_local_exec: bool | None = None
) -> dict[str, Any]:
    """Launches Chromium in its own subprocess and opens the document. ``unavailable`` means it
    did not run at all; ``error`` means it started but was aborted."""
    timeout = timeout or TIMEOUT_SECONDS
    allow_unsandboxed = (
        allow_local_exec
        if allow_local_exec is not None
        else os.environ.get(ALLOW_LOCAL_EXEC_ENV) == "1"
    )
    with tempfile.TemporaryDirectory(prefix="agent_eval_browser_") as tmp:
        page_file = Path(tmp) / "page.html"
        page_file.write_text(html, encoding="utf-8")
        args = [
            sys.executable,
            "-c",
            _RUNNER,
            str(page_file),
            str(MAX_CLICKS),
            "1" if allow_unsandboxed else "0",
        ]
        try:
            # a new process group so a timeout can kill Chromium's own child processes too.
            proc = subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                cwd=tmp,
                start_new_session=True,
            )
        except OSError as exc:
            return {"unavailable": f"Could not start the browser execution process: {exc}"}
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            return {
                "error": f"Browser execution exceeded {timeout}s and was aborted (suspected hang/infinite loop)"
            }
    last = (stdout or "").strip().splitlines()[-1:] or [""]
    try:
        return cast("dict[str, Any]", json.loads(last[0]))
    except (json.JSONDecodeError, ValueError):
        return {
            "error": "Could not read the browser execution result: "
            + (stderr or stdout or "")[-300:]
        }


def _kill_group(proc: subprocess.Popen[str]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, AttributeError):  # Windows (no killpg) or already exited
        proc.kill()
    try:
        proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        pass


# The runner that executes in its own subprocess. argv: page file, max clicks, allow unsandboxed (1/0).
_RUNNER = r'''
import json, sys
from pathlib import Path

html = Path(sys.argv[1]).read_text(encoding="utf-8")
max_clicks = int(sys.argv[2])
allow_unsandboxed = sys.argv[3] == "1"
out = {"page_errors": [], "click_errors": [], "console_errors": [], "blocked_requests": [], "clicked": 0}


def emit():
    print(json.dumps(out, ensure_ascii=False))
    sys.exit(0)


try:
    from playwright.sync_api import Error as PwError, sync_playwright
except ImportError:
    out = {"unavailable": "Browser execution tool (Playwright) is not installed"}
    emit()

with sync_playwright() as p:
    browser = None
    try:
        browser = p.chromium.launch(headless=True, chromium_sandbox=True)
        out["sandbox"] = True
    except PwError as exc:
        msg = str(exc)
        if "Executable doesn't exist" in msg or "playwright install" in msg:
            out = {"unavailable": "Browser (Chromium) is not installed — python -m playwright install chromium"}
            emit()
        if not allow_unsandboxed:
            out = {"unavailable": "Cannot enable the browser sandbox in this environment — not run. Set "
                                  "AGENT_EVALUATOR_ALLOW_LOCAL_CODE_EXEC=1 to allow running without a sandbox"}
            emit()
        browser = p.chromium.launch(headless=True)
        out["sandbox"] = False
    ctx = browser.new_context(service_workers="block", accept_downloads=False, viewport={"width": 1280, "height": 800})
    ctx.set_default_timeout(3000)

    def block(route):
        url = route.request.url
        if url.startswith(("data:", "blob:", "about:")):
            return route.continue_()
        out["blocked_requests"].append(url[:200])
        return route.abort()

    ctx.route("**/*", block)
    page = ctx.new_page()
    phase = {"name": "load"}
    page.on("pageerror", lambda e: out["click_errors" if phase["name"] == "click" else "page_errors"].append(
        (phase.get("label", "") + str(e))[:300]))
    page.on("console", lambda m: m.type == "error" and not m.text.startswith("Failed to load resource")
            and out["console_errors"].append(m.text[:300]))
    page.on("dialog", lambda d: d.dismiss())
    page.on("popup", lambda pp: pp.close())
    try:
        page.set_content(html, wait_until="load", timeout=10000)
    except PwError as exc:
        out["page_errors"].append(("stalled while loading the document: " + str(exc).splitlines()[0])[:300])
    page.wait_for_timeout(500)
    try:
        info = page.evaluate("""() => {
            const text = (document.body && document.body.innerText || "").trim();
            const visual = [...document.querySelectorAll("img,canvas,svg,video")].filter(e => {
                const r = e.getBoundingClientRect(); return r.width > 4 && r.height > 4; }).length;
            return {text_chars: text.length, visual};
        }""")
    except PwError:
        info = {"text_chars": 0, "visual": 0}
    out["text_chars"] = info["text_chars"]
    out["blank"] = info["text_chars"] == 0 and info["visual"] == 0
    phase["name"] = "click"
    buttons = page.locator("button:visible, [role=button]:visible, input[type=button]:visible, input[type=submit]:visible")
    try:
        count = min(buttons.count(), max_clicks)
    except PwError:
        count = 0
    for i in range(count):
        b = buttons.nth(i)
        try:
            label = (b.inner_text(timeout=500) or b.get_attribute("value", timeout=500) or "").strip()[:30]
        except PwError:
            label = ""
        phase["label"] = f"[{label or 'button'}] "
        try:
            if not b.is_enabled(timeout=500):
                continue
            b.click(timeout=1500, no_wait_after=True)
            out["clicked"] += 1
            page.wait_for_timeout(150)
        except PwError:
            continue  # a hidden or vanished button — not counted as an error
    page.close()
    browser.close()
emit()
'''
