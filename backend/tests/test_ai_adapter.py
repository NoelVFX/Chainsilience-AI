"""The adapter sends the right request shape for each kind of model.

Uses a fake OpenAI client, so no network or API key is needed.
"""
from __future__ import annotations

from types import SimpleNamespace

from app.services.ai.adapter import AIClient, _is_reasoning_model


class _BadRequest(Exception):
    status_code = 400


class _FakeCompletions:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=reply))])


def _client(model: str, replies, provider: str = "openai") -> tuple[AIClient, _FakeCompletions]:
    ai = AIClient.__new__(AIClient)
    completions = _FakeCompletions(replies)
    ai._client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    ai.provider = provider
    ai.model = model
    return ai, completions


def test_reasoning_model_detection():
    assert _is_reasoning_model("gpt-5.6-luna")
    assert _is_reasoning_model("gpt-6-luna")
    assert _is_reasoning_model("o4-mini")
    assert not _is_reasoning_model("gpt-4o-mini")
    assert not _is_reasoning_model("nvidia/llama-3.1-nemotron-ultra-253b-v1")


def test_gpt_5_6_luna_uses_reasoning_parameters():
    ai, fake = _client("gpt-5.6-luna", ["ok"])
    assert ai._chat("sys", "user", temperature=0.4) == "ok"
    sent = fake.calls[0]
    assert sent["model"] == "gpt-5.6-luna"
    assert "max_completion_tokens" in sent
    assert "max_tokens" not in sent
    assert "temperature" not in sent
    assert sent["reasoning_effort"] == "none"


def test_older_models_keep_temperature_and_max_tokens():
    ai, fake = _client("gpt-4o-mini", ["ok"])
    ai._chat("sys", "user", temperature=0.4)
    sent = fake.calls[0]
    assert sent["temperature"] == 0.4
    assert "max_tokens" in sent
    assert "reasoning_effort" not in sent


def test_nemotron_is_not_treated_as_openai_reasoning_model():
    ai, fake = _client("gpt-5.6-luna", ["ok"], provider="nvidia")
    ai._chat("sys", "user")
    assert "max_tokens" in fake.calls[0]


def test_rejected_optional_fields_are_dropped_one_at_a_time():
    ai, fake = _client("gpt-5.6-luna", [_BadRequest("json"), _BadRequest("effort"), '{"a": 1}'])
    assert ai._chat("sys", "user", json_mode=True) == '{"a": 1}'
    assert "response_format" in fake.calls[0]
    assert "response_format" not in fake.calls[1] and "reasoning_effort" in fake.calls[1]
    assert "reasoning_effort" not in fake.calls[2]


def test_timeouts_are_not_retried():
    ai, fake = _client("gpt-5.6-luna", [TimeoutError("slow"), "never"])
    assert ai._chat("sys", "user", json_mode=True) is None
    assert len(fake.calls) == 1


def test_empty_reply_falls_back():
    ai, fake = _client("gpt-5.6-luna", [""])
    assert ai._chat("sys", "user") is None
