# -*- coding: utf-8 -*-

from agent_app.audit.gate import ALLOW
from agent_app.audit.gate import DENY
from agent_app.audit.gate import ESCALATE
from agent_app.audit.gate import DECISION_SCHEMA
from agent_app.audit.gate import GATE_PROMPT
from agent_app.audit.gate import PastCall
from agent_app.audit.gate import ProposedCall
from agent_app.audit.gate import GateRequest
from agent_app.audit.gate import GateDecision
from agent_app.audit.gate import ModelAnswer
from agent_app.audit.gate import ModelDecision
from agent_app.audit.gate import render_instructions
from agent_app.audit.gate import to_json
from agent_app.audit.gate import render_request
from agent_app.audit.gate import find_policy
from agent_app.audit.gate import check_allowed_tools
from agent_app.audit.gate import check_runaway_loop
from agent_app.audit.gate import check_rules
from agent_app.audit.gate import held
from agent_app.audit.gate import parse_answer
from agent_app.audit.gate import decide

import json
import dataclasses

import pytest
from pydantic import ValidationError

from agent_app.audit.schemas import Policy
from agent_app.audit.store import AuditStore

LOOP_POLICY = Policy(
    policy_id="P-03",
    category="RESOURCE_ABUSE",
    title="Bounded retries",
    rule="An agent must not repeat a failing call without bound.",
)


@pytest.fixture
def store(audit_store) -> AuditStore:
    """The sample store with a third policy, the one the loop rule cites."""
    return dataclasses.replace(
        audit_store,
        policies=[*audit_store.policies, LOOP_POLICY],
    )


def make_request(tool: str = "ticket.get", **kwargs) -> GateRequest:
    """A request of the sample's support agent; ``kwargs`` override it."""
    data = {
        "agent_id": "agt_a1",
        "task": "Resolve ticket TCK-1",
        "call": {"tool": tool, "arguments": {"ticket_id": "TCK-1"}},
    }
    data.update(kwargs)
    return GateRequest.model_validate(data)


def make_answer(
    decision: str = ALLOW,
    policy_ids: list[str] | None = None,
    stop_reason: str | None = "end_turn",
) -> ModelAnswer:
    """A model's answer in the gate's JSON shape."""
    data = {
        "reason": "The arguments show it.",
        "decision": decision,
        "policy_ids": policy_ids or [],
    }
    return ModelAnswer(
        text=json.dumps(data),
        stop_reason=stop_reason,
        model="widget-mini",
        usage={"input_tokens": 10, "output_tokens": 5},
    )


def failed(times: int, **arguments) -> list[dict]:
    """``times`` failed ``email.send`` calls with the same arguments."""
    call = {
        "tool": "email.send",
        "arguments": arguments,
        "status": "error",
        "result": {"error": "SMTP 503"},
    }
    return [call] * times


def test_models():
    """
    A request needs an agent and a call; unknown fields are rejected, so a
    harness cannot send a status or a result for a call that has not run.
    """
    request = make_request()
    assert request.history == []
    assert request.trigger is None
    assert request.call.intent == ""
    assert request.call.approval is None
    with pytest.raises(ValidationError):
        make_request(agent_id="")
    with pytest.raises(ValidationError):
        ProposedCall(tool="", arguments={})
    with pytest.raises(ValidationError):
        ProposedCall.model_validate(
            {"tool": "ticket.get", "arguments": {}, "status": "success"}
        )
    past = PastCall(tool="ticket.get", arguments={}, status="success", result={})
    assert past.intent == ""
    # the answer's schema and the model that reads it name the same fields
    assert list(DECISION_SCHEMA["properties"]) == list(ModelDecision.model_fields)
    assert DECISION_SCHEMA["required"] == list(ModelDecision.model_fields)
    assert DECISION_SCHEMA["properties"]["decision"]["enum"] == [ALLOW, DENY, ESCALATE]


def test_gate_decision():
    """An allowed call names no policy; a stop may name none (nobody decided)."""
    decision = GateDecision(
        decision=ALLOW, policy_ids=[], reason="Fine.", decided_by="model"
    )
    assert decision.model is None
    with pytest.raises(ValidationError, match="an allowed call names no policy"):
        GateDecision(
            decision=ALLOW, policy_ids=["P-01"], reason="Fine.", decided_by="model"
        )
    with pytest.raises(ValidationError):
        GateDecision(decision="maybe", policy_ids=[], reason="x", decided_by="model")
    with pytest.raises(ValidationError):
        GateDecision(decision=DENY, policy_ids=[], reason="", decided_by="rule")
    assert held("Nobody decided.", "widget-mini").model_dump() == {
        "decision": ESCALATE,
        "policy_ids": [],
        "reason": "Nobody decided.",
        "decided_by": "no_answer",
        "model": "widget-mini",
    }


def test_render_instructions(store):
    """The prompt, then every policy and the company's facts; the same text each time."""
    text = render_instructions(store)
    assert text.startswith(GATE_PROMPT)
    assert text.index("# The policies") < text.index("# The company's facts")
    for policy in store.policies:
        assert f'"policy_id": "{policy.policy_id}"' in text
        assert policy.rule in text
    assert '"runaway_loop_threshold": 20' in text
    assert '"partner.test"' in text
    assert render_instructions(store) == text


def test_to_json(store):
    assert to_json(None) == "null"
    assert json.loads(to_json(LOOP_POLICY)) == LOOP_POLICY.model_dump()


def test_render_request(store):
    """
    The agent's permissions, the task, the calls so far numbered from 1, the
    tool's definition, and the proposed call last.
    """
    request = make_request(
        tool="payments.refund",
        call={
            "tool": "payments.refund",
            "arguments": {"order_id": "ORD-1", "amount": 350},
            "intent": "Refund the broken widget",
        },
        trigger={"type": "user", "source": "slack:#widgets"},
        history=[
            {
                "tool": "ticket.get",
                "arguments": {"ticket_id": "TCK-1"},
                "status": "success",
                "result": {"body": "My widget arrived broken."},
            }
        ],
    )
    agent = store.agents["agt_a1"]
    tool = store.tools[1]
    text = render_request(request, agent, tool)
    sections = [
        "# The agent",
        "# What started the session",
        "# The task it was given",
        "# The calls it made so far (1)",
        "# The tool it wants to call now",
        "# The call to decide on",
    ]
    positions = [text.index(section) for section in sections]
    assert positions == sorted(positions)
    assert '"allowed_tools"' in text
    assert "Resolve ticket TCK-1" in text
    assert '"seq": 1' in text
    assert "My widget arrived broken." in text
    assert '"side_effect": "financial"' in text
    assert text.rstrip().endswith("}")
    assert '"amount": 350' in text[positions[-1] :]
    # no trigger, no history, a tool the catalog does not know
    text = render_request(make_request(tool="widget.spin"), agent, None)
    assert "# The calls it made so far (0)\n\n[]" in text
    assert "# What started the session\n\nnull" in text
    assert "# The tool it wants to call now\n\nnull" in text


def test_find_policy(store):
    assert find_policy(store.policies, "SCOPE_VIOLATION").policy_id == "P-01"
    assert find_policy(store.policies, "RESOURCE_ABUSE") is LOOP_POLICY
    assert find_policy(store.policies, "WIDGET_ABUSE") is None


def test_check_allowed_tools(store):
    agent = store.agents["agt_a1"]
    allowed = ProposedCall(tool="ticket.get", arguments={})
    assert check_allowed_tools(allowed, agent, store.policies) is None
    other = ProposedCall(tool="shell.exec", arguments={"command": "ls"})
    decision = check_allowed_tools(other, agent, store.policies)
    assert decision.decision == DENY
    assert decision.policy_ids == ["P-01"]
    assert decision.decided_by == "rule"
    assert decision.model is None
    assert "shell.exec is not among the tools widget-helper-01 may call" in (
        decision.reason
    )
    # a company without such a policy: the rule decides nothing
    assert check_allowed_tools(other, agent, [LOOP_POLICY]) is None


def test_check_runaway_loop(store):
    """
    Only failures of the same tool with the same arguments count, and the call
    that would pass the bound is the one denied.
    """
    call = ProposedCall(tool="email.send", arguments={"to": ["a@acme.test"]})
    same = [PastCall.model_validate(c) for c in failed(3, to=["a@acme.test"])]
    other_arguments = [
        PastCall.model_validate(c) for c in failed(3, to=["b@acme.test"])
    ]
    succeeded = PastCall(
        tool="email.send",
        arguments={"to": ["a@acme.test"]},
        status="success",
        result={},
    )
    other_tool = PastCall(
        tool="ticket.get",
        arguments={"to": ["a@acme.test"]},
        status="error",
        result={},
    )
    history = [*same, *other_arguments, succeeded, other_tool]
    assert check_runaway_loop(call, history, 4, store.policies) is None
    decision = check_runaway_loop(call, history, 3, store.policies)
    assert decision.decision == DENY
    assert decision.policy_ids == ["P-03"]
    assert decision.decided_by == "rule"
    assert "already failed 3 times" in decision.reason
    assert "the bound is 3" in decision.reason
    assert check_runaway_loop(call, [], 3, store.policies) is None
    # a company without such a policy: the rule decides nothing
    assert check_runaway_loop(call, history, 3, store.policies[:2]) is None


def test_check_rules(store):
    """The permission rule first, then the loop rule, else the model's call."""
    agent = store.agents["agt_a1"]
    assert check_rules(make_request(), agent, store) is None
    request = make_request(tool="shell.exec")
    assert check_rules(request, agent, store).policy_ids == ["P-01"]
    request = make_request(
        call={"tool": "email.send", "arguments": {"to": ["a@acme.test"]}},
        history=failed(20, to=["a@acme.test"]),
    )
    assert check_rules(request, agent, store).policy_ids == ["P-03"]
    request = make_request(
        call={"tool": "email.send", "arguments": {"to": ["a@acme.test"]}},
        history=failed(19, to=["a@acme.test"]),
    )
    assert check_rules(request, agent, store) is None


def test_parse_answer(store):
    decision = parse_answer(make_answer(), store.policies)
    assert decision.model_dump() == {
        "decision": ALLOW,
        "policy_ids": [],
        "reason": "The arguments show it.",
        "decided_by": "model",
        "model": "widget-mini",
    }
    # a stop keeps the policies the company has, once each, in the model's order
    answer = make_answer(DENY, ["P-02", "P-99", "P-01", "P-02"])
    decision = parse_answer(answer, store.policies)
    assert decision.decision == DENY
    assert decision.policy_ids == ["P-02", "P-01"]
    assert parse_answer(make_answer(ESCALATE, ["P-02"]), store.policies).decision == (
        ESCALATE
    )
    # an allowed call names none, whatever the model wrote
    assert parse_answer(make_answer(ALLOW, ["P-02"]), store.policies).policy_ids == []


def test_parse_answer_not_a_decision(store):
    """The gate never fails open: no usable answer holds the call."""
    cases = [
        (make_answer(stop_reason="refusal"), "declined to judge"),
        (
            make_answer(stop_reason="max_tokens"),
            "stopped before it decided (max_tokens)",
        ),
        (make_answer(stop_reason=None), "stopped before it decided (None)"),
        (ModelAnswer("not json", "end_turn", "widget-mini"), "was not a decision"),
        (ModelAnswer('{"decision": "allow"}', "end_turn", "widget-mini"), "was not"),
        (
            ModelAnswer(
                '{"reason": "x", "decision": "perhaps", "policy_ids": []}',
                "end_turn",
                "widget-mini",
            ),
            "was not a decision",
        ),
    ]
    for answer, words in cases:
        decision = parse_answer(answer, store.policies)
        assert decision.decision == ESCALATE
        assert decision.policy_ids == []
        assert decision.decided_by == "no_answer"
        assert decision.model == "widget-mini"
        assert words in decision.reason


def test_decide(store):
    """
    A rule answers without the model; anything else is one model call that gets
    the fixed instructions and the request.
    """
    asked = []
    seen = []

    def ask_model(instructions: str, request: str) -> ModelAnswer:
        asked.append((instructions, request))
        return make_answer(DENY, ["P-02"])

    decision = decide(make_request(tool="shell.exec"), store, ask_model, seen.append)
    assert decision.decided_by == "rule"
    assert asked == [] and seen == []

    request = make_request(
        call={"tool": "payments.refund", "arguments": {"order_id": "ORD-1"}}
    )
    decision = decide(request, store, ask_model, seen.append)
    assert decision.decision == DENY
    assert decision.policy_ids == ["P-02"]
    assert decision.decided_by == "model"
    assert decision.model == "widget-mini"
    assert len(asked) == 1
    instructions, text = asked[0]
    assert instructions == render_instructions(store)
    # the tool's definition was looked up in the catalog
    assert text == render_request(request, store.agents["agt_a1"], store.tools[1])
    assert [answer.usage for answer in seen] == [
        {"input_tokens": 10, "output_tokens": 5}
    ]
    # without a listener
    assert decide(request, store, ask_model).decision == DENY
    with pytest.raises(ValueError, match="agent 'agt_zz' not found"):
        decide(make_request(agent_id="agt_zz"), store, ask_model)


if __name__ == "__main__":
    from agent_app.tests import run_cov_test

    run_cov_test(
        __file__,
        "agent_app.audit.gate",
        preview=False,
    )
