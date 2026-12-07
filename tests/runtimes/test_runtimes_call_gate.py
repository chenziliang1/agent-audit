# -*- coding: utf-8 -*-

from agent_app.runtimes.call_gate import MAX_TOKENS
from agent_app.runtimes.call_gate import EFFORT
from agent_app.runtimes.call_gate import TIMEOUT_SECONDS
from agent_app.runtimes.call_gate import make_ask_model
from agent_app.runtimes.call_gate import get_ask_model
from agent_app.runtimes.call_gate import app
from agent_app.runtimes.call_gate import invoke
from agent_app.runtimes.call_gate import main

import json
import types

import pytest
from starlette.exceptions import HTTPException

from agent_app.one.api import one
from agent_app.audit.gate import DECISION_SCHEMA
from agent_app.audit.gate import ModelAnswer
from agent_app.runtimes import call_gate

ANSWER = {
    "reason": "The task asks for this ticket.",
    "decision": "allow",
    "policy_ids": [],
}


class FakeUsage:
    """The token counts of a message, with a field that is not a number."""

    def to_dict(self) -> dict:
        return {
            "input_tokens": 12,
            "output_tokens": 7,
            "cache_read_input_tokens": 900,
            "service_tier": "standard",
            "server_tool_use": None,
        }


class FakeMessages:
    """Stands in for ``client.messages``: records the call, answers ``ANSWER``."""

    def __init__(self):
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return types.SimpleNamespace(
            content=[
                types.SimpleNamespace(type="thinking", thinking="hmm"),
                types.SimpleNamespace(type="text", text=json.dumps(ANSWER)),
            ],
            stop_reason="end_turn",
            model="widget-mini-20260101",
            usage=FakeUsage(),
        )


class FakeClient:
    def __init__(self):
        self.messages = FakeMessages()


def make_payload(**kwargs) -> dict:
    payload = {
        "agent_id": "agt_a1",
        "task": "Resolve ticket TCK-1",
        "call": {"tool": "ticket.get", "arguments": {"ticket_id": "TCK-1"}},
    }
    payload.update(kwargs)
    return payload


def test_make_ask_model():
    """
    One model call: the instructions as a cached system block, the request as
    the user's message, the answer in the gate's JSON schema, thinking unless
    it is switched off. The answer is the text blocks, the stop reason, the model that
    answered, and the token counts that are numbers.
    """
    client = FakeClient()
    ask_model = make_ask_model("fake-key", "widget-mini", client=client)
    answer = ask_model("the instructions", "the request")
    assert answer == ModelAnswer(
        text=json.dumps(ANSWER),
        stop_reason="end_turn",
        model="widget-mini-20260101",
        usage={
            "input_tokens": 12,
            "output_tokens": 7,
            "cache_read_input_tokens": 900,
        },
    )
    assert client.messages.calls == [
        {
            "model": "widget-mini",
            "max_tokens": MAX_TOKENS,
            "thinking": {"type": "adaptive"},
            "output_config": {
                "effort": EFFORT,
                "format": {"type": "json_schema", "schema": DECISION_SCHEMA},
            },
            "system": [
                {
                    "type": "text",
                    "text": "the instructions",
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "messages": [{"role": "user", "content": "the request"}],
        }
    ]
    ask_model = make_ask_model("fake-key", "widget-mini", thinking=False, client=client)
    ask_model("the instructions", "the request")
    assert client.messages.calls[-1]["thinking"] == {"type": "disabled"}


def test_make_ask_model_makes_its_client(monkeypatch):
    """Without a client, one is made from the key, with the gate's timeout."""
    made = []

    def make_client(**kwargs):
        made.append(kwargs)
        return FakeClient()

    monkeypatch.setattr(call_gate.anthropic, "Anthropic", make_client)
    ask_model = make_ask_model("fake-key", "widget-mini")
    assert made == [{"api_key": "fake-key", "timeout": TIMEOUT_SECONDS}]
    assert ask_model("i", "r").model == "widget-mini-20260101"


def test_get_ask_model(monkeypatch):
    """Built once per process, from the config, on the first request."""
    made = []

    def make(api_key: str, model_id: str):
        made.append((api_key, model_id))
        return lambda instructions, request: None

    monkeypatch.setattr(call_gate, "_ask_model", None)
    monkeypatch.setattr(call_gate, "make_ask_model", make)
    first = get_ask_model()
    assert get_ask_model() is first
    assert made == [(one.config.anthropic_api_key, one.config.call_gate_model_id)]


def test_invoke(monkeypatch, audit_store):
    """A rule answers without the model; anything else is the model's answer."""
    client = FakeClient()
    monkeypatch.setitem(one.__dict__, "audit_store", audit_store)
    monkeypatch.setattr(
        call_gate,
        "_ask_model",
        make_ask_model("fake-key", "widget-mini", client=client),
    )
    assert invoke(make_payload()) == {
        **ANSWER,
        "decided_by": "model",
        "model": "widget-mini-20260101",
    }
    assert len(client.messages.calls) == 1
    # the policies of the store are what the model was given
    assert '"policy_id": "P-02"' in client.messages.calls[0]["system"][0]["text"]
    answer = invoke(make_payload(call={"tool": "shell.exec", "arguments": {}}))
    assert answer["decision"] == "deny"
    assert answer["policy_ids"] == ["P-01"]
    assert answer["decided_by"] == "rule"
    assert answer["model"] is None
    assert len(client.messages.calls) == 1


def test_invoke_bad_payload(monkeypatch, audit_store):
    """
    A payload that does not validate, or names an agent that does not exist,
    is a 400 that says what is wrong; no model is called.
    """
    monkeypatch.setitem(one.__dict__, "audit_store", audit_store)
    monkeypatch.setattr(call_gate, "_ask_model", None)
    monkeypatch.setattr(call_gate, "make_ask_model", None)
    with pytest.raises(HTTPException) as info:
        invoke({"agent_id": "agt_a1", "task": "x"})
    assert info.value.status_code == 400
    assert info.value.detail[0]["loc"] == ("call",)
    with pytest.raises(HTTPException) as info:
        invoke(make_payload(agent_id="widget-helper-01"))
    assert info.value.status_code == 400
    assert "whose agent_id is 'agt_a1'" in info.value.detail


def test_main(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(app, "run", lambda: calls.append("run"))
    main()
    assert calls == ["run"]
    assert "Loaded the config of 'dev'" in capsys.readouterr().out


if __name__ == "__main__":
    from agent_app.tests import run_cov_test

    run_cov_test(
        __file__,
        "agent_app.runtimes.call_gate",
        preview=False,
    )
