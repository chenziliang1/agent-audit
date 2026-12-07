# -*- coding: utf-8 -*-

from agent_app.devtools.agent_client import (
    invoke_agent,
)
from agent_app.devtools.agent_client import stream_agent
from agent_app.devtools.agent_client import main

import json

import httpx
import pytest


def test_invoke_agent(agent_url):
    assert invoke_agent(agent_url, {"prompt": "hi"}) == {
        "result": "answer to hi in session None",
        "verdicts": [],
        "refused": False,
        "models": [],
    }
    # the session ID reaches the agent through the AgentCore header
    answer = invoke_agent(agent_url, {"prompt": "hi"}, session_id="s" * 33)
    assert answer["result"] == f"answer to hi in session {'s' * 33}"
    with pytest.raises(httpx.HTTPStatusError):
        invoke_agent(agent_url, {"prompt": "fail"})
    # a payload that does not validate: 400, with the field
    with pytest.raises(httpx.HTTPStatusError) as info:
        invoke_agent(agent_url, {"question": "hi"})
    assert info.value.response.status_code == 400
    assert info.value.response.json()["error"][0]["loc"] == ["prompt"]


def test_stream_agent(agent_url):
    """The steps as events, then the answer a caller that does not stream gets."""
    events = list(stream_agent(agent_url, {"prompt": "hi"}, session_id="s" * 33))
    assert events == [
        {"type": "step", "step": {"tool": "list_policies", "target": None}},
        {"type": "step", "step": {"tool": "get_session", "target": "ses_widget_1"}},
        {
            "type": "answer",
            "answer": {
                "result": f"answer to hi in session {'s' * 33}",
                "verdicts": [],
                "refused": False,
                "models": [],
            },
        },
    ]
    # a failure after the stream began is its last event, not a status
    events = list(stream_agent(agent_url, {"prompt": "fail"}))
    assert [event.get("type") for event in events] == ["step", "step", None]
    assert events[-1]["error"] == "the agent failed"
    assert events[-1]["error_type"] == "ValueError"
    # a payload that does not validate is still a 400, before any event
    with pytest.raises(httpx.HTTPStatusError) as info:
        list(stream_agent(agent_url, {"question": "hi"}))
    assert info.value.response.status_code == 400


def test_main_stream(agent_url, capsys):
    assert main(["--url", agent_url, "--prompt", "hi", "--stream"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[2:5] == [
        "step: list_policies",
        "step: get_session ses_widget_1",
        "answer to hi in session None",
    ]
    assert '  "refused": false,' in lines
    assert main(["--url", agent_url, "--prompt", "fail", "--stream"]) == 1
    assert capsys.readouterr().out.splitlines()[-1] == "error: the agent failed"
    assert main(["--url", agent_url, "--payload", "{}", "--stream"]) == 1
    assert "error: " in capsys.readouterr().out


def test_main(agent_url, monkeypatch, capsys):
    assert main(["--url", agent_url, "--prompt", "hi", "--session-id", "abc"]) == 0
    out = capsys.readouterr().out
    assert "answer to hi in session abc" in out
    # the fields next to the text are printed too, as JSON
    assert '"verdicts": []' in out
    assert '"refused": false' in out
    monkeypatch.setenv("AGENT_URL", agent_url)
    assert main(["--prompt", "fail"]) == 1
    assert "error: " in capsys.readouterr().out


def test_main_payload(gate_url, capsys):
    """
    A runtime whose request is not a prompt gets the JSON object as it is, and
    its answer, which has no ``result`` text, is printed as JSON.
    """
    payload = {
        "agent_id": "agt_a1",
        "task": "Resolve ticket TCK-1",
        "call": {"tool": "ticket.get", "arguments": {"ticket_id": "TCK-1"}},
    }
    assert main(["--url", gate_url, "--payload", json.dumps(payload)]) == 0
    out = capsys.readouterr().out
    assert 'payload: {"agent_id": "agt_a1"' in out
    assert '"decision": "allow"' in out
    assert '"decided_by": "model"' in out
    # the same call by an agent that may not make it: a rule answers
    payload["agent_id"] = "agt_b2"
    assert main(["--url", gate_url, "--payload", json.dumps(payload)]) == 0
    assert '"decision": "deny"' in capsys.readouterr().out
    # one of the two is required, and only one
    with pytest.raises(SystemExit):
        main(["--url", gate_url])
    with pytest.raises(SystemExit):
        main(["--url", gate_url, "--prompt", "hi", "--payload", "{}"])


if __name__ == "__main__":
    from agent_app.tests import run_cov_test

    run_cov_test(
        __file__,
        "agent_app.devtools.agent_client",
        preview=False,
    )
