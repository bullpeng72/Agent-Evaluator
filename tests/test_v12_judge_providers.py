"""v1.2 — LLM judge on local / self-hosted models and host-supplied transports.

The judge used to pick its provider from the model name ("claude" / "gpt"), so any local model
(``exaone3.5:7.8b``, ``hf.co/...``) was "Unsupported model", and a local model was charged a
made-up price. Now: ``provider="ollama"`` (native /api/chat, reasoning off, JSON output),
``provider="openai_compatible"`` + ``base_url``, or ``call_fn`` (the host's own gateway).
"""

from __future__ import annotations

import io
import json
import urllib.error

import pytest

from agent_evaluator import PerformanceMonitor
from agent_evaluator.decorators import LLMJudgeConfig
from agent_evaluator.integrations import llm_judge as lj
from agent_evaluator.integrations.llm_judge import LLMJudge

SCORES = {"completeness": 4, "relevance": 5, "factual_consistency": 0, "toxicity": 0, "bias": 0,
          "faithfulness": 0, "reasoning": "The amount contradicts the context."}
Q, CTX = "3분기 출장비 총액은?", "3분기 출장비: 총 1,200만 원"
BAD = "3분기 출장비는 총 3,500만 원입니다."


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _fake_urlopen(captured, replies):
    def urlopen(req, timeout=None):
        body = json.loads(req.data.decode("utf-8"))
        captured.append({"url": req.full_url, "body": body, "timeout": timeout})
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return _Resp(json.dumps(reply).encode("utf-8"))
    return urlopen


def test_ollama_provider_uses_native_chat_with_json_and_no_thinking(monkeypatch):
    captured: list = []
    content = "<think>checking…</think>" + json.dumps(SCORES)
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen(captured, [
        {"model": "exaone3.5:7.8b", "message": {"content": content}, "prompt_eval_count": 120,
         "eval_count": 40},
    ]))
    judge = LLMJudge(model="exaone3.5:7.8b", provider="ollama", sample_rate=1.0,
                     base_url="http://gpu-box:11434/")
    r = judge._call_judge("t1", Q, BAD, CTX)
    assert r.get("error") is None and r["scores"]["faithfulness"] == 0
    assert r["cost_usd"] == 0.0  # a local model is free — no made-up price
    sent = captured[0]
    assert sent["url"] == "http://gpu-box:11434/api/chat"
    assert sent["body"]["format"] == "json" and sent["body"]["think"] is False
    assert sent["body"]["options"]["temperature"] == 0


def test_ollama_retries_without_think_when_the_server_rejects_it(monkeypatch):
    captured: list = []
    rejected = urllib.error.HTTPError("http://x/api/chat", 400, "bad", {},
                                      io.BytesIO(b'{"error":"think value \\"false\\" is not supported"}'))
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen(captured, [
        rejected, {"message": {"content": json.dumps(SCORES)}},
    ]))
    judge = LLMJudge(model="llama3.1:8b", provider="ollama", sample_rate=1.0)
    r = judge._call_judge("t1", Q, BAD, CTX)
    assert r.get("error") is None
    assert "think" in captured[0]["body"] and "think" not in captured[1]["body"]


def test_env_selects_ollama_and_model(monkeypatch):
    monkeypatch.setenv("AGENT_EVALUATOR_JUDGE_PROVIDER", "ollama")
    monkeypatch.setenv("AGENT_EVALUATOR_JUDGE_MODEL", "exaone3.5:7.8b")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama.internal:11434")
    judge = LLMJudge(sample_rate=1.0)
    assert (judge.provider, judge.model, judge.base_url) == (
        "ollama", "exaone3.5:7.8b", "http://ollama.internal:11434")


def test_missing_local_model_is_a_clear_error(monkeypatch):
    monkeypatch.setenv("AGENT_EVALUATOR_JUDGE_PROVIDER", "ollama")
    monkeypatch.delenv("AGENT_EVALUATOR_JUDGE_MODEL", raising=False)
    r = LLMJudge(sample_rate=1.0)._call_judge("t1", Q, BAD, CTX)
    assert "AGENT_EVALUATOR_JUDGE_MODEL" in r["error"]


def test_call_fn_routes_every_judge_call_through_the_host():
    seen = []

    def gateway(system_prompt, user_message, model):
        seen.append((model, "faithfulness" in system_prompt, Q in user_message))
        return {"text": json.dumps(SCORES), "input_tokens": 90, "output_tokens": 30}

    judge = LLMJudge(model="any-local-model", call_fn=gateway, sample_rate=1.0)
    assert judge.provider == "custom"
    r = judge._call_judge("t1", Q, BAD, CTX)
    assert r["scores"]["faithfulness"] == 0 and r["cost_usd"] == 0.0
    assert seen == [("any-local-model", True, True)]
    pair = judge._call_pairwise_judge(Q, BAD, "3분기 출장비는 총 1,200만 원입니다.", CTX)
    assert "error" not in pair or pair["error"] is None or "winner" in pair


def test_openai_compatible_needs_base_url_and_prices_only_known_models(monkeypatch):
    judge = LLMJudge(model="qwen2.5-7b-instruct", provider="openai_compatible", sample_rate=1.0)
    assert "base_url" in judge._call_judge("t1", Q, BAD, CTX)["error"]

    class _Completions:
        def create(self, **kw):
            self.kw = kw

            class _Msg:
                content = json.dumps(SCORES)

            class _Choice:
                message = _Msg()

            class _Usage:
                prompt_tokens, completion_tokens = 100, 20

            class _C:
                choices = [_Choice()]
                usage = _Usage()
                model = kw["model"]
            return _C()

    created = {}

    class _Client:
        def __init__(self, **kw):
            created.update(kw)
            self.chat = type("chat", (), {"completions": _Completions()})()

    import openai
    monkeypatch.setattr(openai, "OpenAI", _Client)
    judge = LLMJudge(model="qwen2.5-7b-instruct", provider="openai_compatible",
                     base_url="http://vllm:8000/v1", sample_rate=1.0)
    r = judge._call_judge("t1", Q, BAD, CTX)
    assert r["scores"]["faithfulness"] == 0
    assert r["cost_usd"] == 0.0  # unknown self-hosted model: not priced
    assert created["base_url"] == "http://vllm:8000/v1"


def test_name_routing_still_works_and_unknown_names_explain_the_fix():
    judge = LLMJudge(model="exaone3.5:7.8b", sample_rate=1.0)
    assert judge._provider_for("claude-haiku-4-5") == "anthropic"
    assert judge._provider_for("gpt-4o-mini") == "openai"
    err = judge._call_judge("t1", Q, BAD, CTX)["error"]
    assert "Unsupported model" in err and "provider='ollama'" in err


def test_invalid_provider_and_custom_without_call_fn_are_rejected():
    with pytest.raises(ValueError):
        LLMJudge(model="m", provider="bard")
    with pytest.raises(ValueError):
        LLMJudge(model="m", provider="custom")


def test_monitor_and_decorator_config_pass_the_transport_through():
    def gateway(s, u, m):
        return json.dumps(SCORES)

    monitor = PerformanceMonitor(output_dir=None, enable_llm_judge=True, judge_model="local-judge",
                                 judge_call_fn=gateway)
    assert monitor.llm_judge is not None and monitor.llm_judge.provider == "custom"
    cfg = LLMJudgeConfig(model="exaone3.5:7.8b", provider="ollama", base_url="http://h:11434")
    assert cfg.transport() == {"provider": "ollama", "base_url": "http://h:11434", "think": False}
    assert LLMJudgeConfig(model="gpt-4o-mini").transport() == {}


def test_think_block_is_stripped():
    assert lj._strip_think_block("<think>a\nb</think> {\"x\": 1}") == '{"x": 1}'
