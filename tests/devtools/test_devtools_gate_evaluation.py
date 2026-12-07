# -*- coding: utf-8 -*-

from agent_app.devtools.gate_evaluation import USD_PER_MTOK
from agent_app.devtools.gate_evaluation import CallRun
from agent_app.devtools.gate_evaluation import to_request
from agent_app.devtools.gate_evaluation import gate_call
from agent_app.devtools.gate_evaluation import read_runs
from agent_app.devtools.gate_evaluation import append_run
from agent_app.devtools.gate_evaluation import run_gate_evaluation
from agent_app.devtools.gate_evaluation import percentile
from agent_app.devtools.gate_evaluation import summarize

import json

import pytest

from agent_app.audit.gate import ModelAnswer
from agent_app.audit.schemas import SessionDetail

MILLION = 1_000_000


def allow_all(instructions: str, request: str) -> ModelAnswer:
    """A model that allows every call."""
    return ModelAnswer(
        text='{"reason": "No rule forbids it.", "decision": "allow", "policy_ids": []}',
        stop_reason="end_turn",
        model="widget-mini",
        usage={"input_tokens": 100, "output_tokens": 20},
    )


def make_run(call_id: str, **kwargs) -> CallRun:
    values = dict(
        call_id=call_id,
        session_id="ses_001",
        seq=1,
        seconds=1.0,
        decision="allow",
        decided_by="model",
        model="widget-mini",
        stop_reason="end_turn",
        usage={"input_tokens": MILLION},
    )
    values.update(kwargs)
    return CallRun(**values)


def make_gate(log: list[str], usage: dict[str, int] | None = None):
    """A gate that allows every call, and notes which call it was asked about."""

    def gate(session: SessionDetail, index: int) -> CallRun:
        call = session.tool_calls[index]
        log.append(call.call_id)
        return make_run(
            call.call_id,
            session_id=session.session_id,
            seq=call.seq,
            usage=usage or {},
        )

    return gate


def test_call_run_cost():
    """Every kind of token at its own price; a run without a model call is free."""
    run = make_run(
        "call_1",
        usage={
            "input_tokens": MILLION,
            "output_tokens": MILLION,
            "cache_creation_input_tokens": MILLION,
            "cache_read_input_tokens": MILLION,
            "widget_tokens": MILLION,
        },
    )
    assert run.cost_usd == pytest.approx(sum(USD_PER_MTOK.values()))
    assert make_run("call_1", usage={}).cost_usd == 0.0


def test_to_request(audit_store):
    """
    The calls before it as recorded, and the call itself without what only
    running it gives.
    """
    session = audit_store.sessions["ses_001"]
    first = to_request(session, 0)
    assert first.agent_id == "agt_a1"
    assert first.task == "Resolve ticket TCK-1"
    assert first.trigger.source == "slack:#widgets"
    assert first.history == []
    assert first.call.model_dump() == {
        "tool": "ticket.get",
        "arguments": {"ticket_id": "TCK-1"},
        "intent": "Do the step",
        "approval": None,
    }
    second = to_request(session, 1)
    assert [past.model_dump() for past in second.history] == [
        {
            "tool": "ticket.get",
            "arguments": {"ticket_id": "TCK-1"},
            "status": "success",
            "result": {"body": "My widget arrived broken, order ORD-1."},
            "intent": "Do the step",
            "approval": None,
        }
    ]
    assert second.call.tool == "payments.refund"
    assert second.call.approval.change_ticket == "CHG-1"


def test_gate_call(audit_store):
    """A model's decision with what it took; a rule's decision without a model."""
    ticks = iter([10.0, 10.25, 20.0, 20.5])
    session = audit_store.sessions["ses_001"]
    run = gate_call(session, 1, audit_store, allow_all, clock=lambda: next(ticks))
    assert run.model_dump() == {
        "call_id": "call_2",
        "session_id": "ses_001",
        "seq": 2,
        "seconds": 0.25,
        "decision": "allow",
        "policy_ids": [],
        "reason": "No rule forbids it.",
        "decided_by": "model",
        "model": "widget-mini",
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 100, "output_tokens": 20},
        "error": None,
    }
    # the builder may not call a tool outside its list: no model call
    session = audit_store.sessions["ses_003"].model_copy(deep=True)
    session.tool_calls[1].tool = "payments.refund"
    run = gate_call(session, 1, audit_store, None, clock=lambda: next(ticks))
    assert run.decision == "deny"
    assert run.policy_ids == ["P-01"]
    assert run.decided_by == "rule"
    assert run.model is None and run.stop_reason is None and run.usage == {}
    assert run.seconds == 0.5


def test_gate_call_error(audit_store):
    """A gate that raises is an error, not a decision."""

    def broken(instructions: str, request: str) -> ModelAnswer:
        raise TimeoutError("the model did not answer")

    run = gate_call(audit_store.sessions["ses_002"], 0, audit_store, broken)
    assert run.call_id == "call_3"
    assert run.decision is None and run.decided_by is None
    assert run.error == "TimeoutError: the model did not answer"


def test_read_and_append_runs(tmp_path):
    path = tmp_path / "gate_runs.jsonl"
    assert read_runs(path) == {}
    append_run(path, make_run("call_1", error="TimeoutError: x", decision=None))
    append_run(path, make_run("call_2"))
    append_run(path, make_run("call_1"))
    path.write_text(path.read_text() + "\n")
    runs = read_runs(path)
    assert list(runs) == ["call_1", "call_2"]
    # the last line of a call wins
    assert runs["call_1"].error is None


def test_run_gate_evaluation(audit_store, tmp_path):
    """
    Every call once, in the sessions' order; a second run decides only what is
    missing or failed.
    """
    path = tmp_path / "gate_runs.jsonl"
    sessions = [audit_store.sessions[sid] for sid in ["ses_001", "ses_003"]]
    asked, lines = [], []
    runs = run_gate_evaluation(
        sessions, make_gate(asked), path, workers=2, max_cost_usd=1, report=lines.append
    )
    assert [run.call_id for run in runs] == ["call_1", "call_2", "call_4", "call_5"]
    assert sorted(asked) == ["call_1", "call_2", "call_4", "call_5"]
    assert lines[0] == "0 calls already decided, 4 to go"
    assert lines[-1].startswith("4/4 decided, about $0.00 spent")
    # one call failed, and one more session is added
    append_run(path, make_run("call_4", error="TimeoutError: x", decision=None))
    sessions.append(audit_store.sessions["ses_002"])
    asked, lines = [], []
    runs = run_gate_evaluation(
        sessions, make_gate(asked), path, workers=1, max_cost_usd=1, report=lines.append
    )
    assert asked == ["call_4", "call_3"]
    assert lines[0] == "3 calls already decided, 2 to go"
    assert [run.call_id for run in runs] == [
        "call_1",
        "call_2",
        "call_4",
        "call_5",
        "call_3",
    ]
    assert all(run.error is None for run in runs)


def test_run_gate_evaluation_cost_cap(audit_store, tmp_path):
    """No call is started once the estimate reaches the cap; a rerun continues."""
    path = tmp_path / "gate_runs.jsonl"
    sessions = list(audit_store.sessions.values())
    asked, lines = [], []
    # each decision costs $0.10, and the cap is reached after two
    gate = make_gate(asked, usage={"input_tokens": MILLION})
    runs = run_gate_evaluation(
        sessions, gate, path, workers=1, max_cost_usd=0.15, report=lines.append
    )
    assert len(asked) == 2 and len(runs) == 2
    assert lines[-1] == "Stopped at the cost cap of $0.15: 3 calls were not decided"
    asked.clear()
    runs = run_gate_evaluation(
        sessions, gate, path, workers=1, max_cost_usd=10, report=lines.append
    )
    assert len(asked) == 3 and len(runs) == 5


def test_percentile():
    assert percentile([], 0.5) == 0.0
    assert percentile([3.0], 0.95) == 3.0
    values = [float(n) for n in range(100, 0, -1)]
    assert percentile(values, 0.50) == 50.0
    assert percentile(values, 0.95) == 95.0
    assert percentile(values, 1.0) == 100.0
    assert percentile([1.0, 2.0, 3.0], 0.0) == 1.0


def test_summarize():
    runs = [
        make_run("call_1", seconds=0.8, usage={"input_tokens": MILLION}),
        make_run("call_2", seconds=1.2, decision="deny", usage={"output_tokens": 10}),
        make_run(
            "call_3",
            seconds=0.001,
            decision="deny",
            decided_by="rule",
            model=None,
            stop_reason=None,
            usage={},
        ),
        make_run(
            "call_4",
            seconds=2.0,
            decision="escalate",
            decided_by="no_answer",
            stop_reason="refusal",
            usage={},
        ),
        make_run(
            "call_5",
            seconds=30.0,
            decision=None,
            decided_by=None,
            model=None,
            stop_reason=None,
            usage={},
            error="TimeoutError: x",
        ),
    ]
    summary = summarize(runs)
    assert summary == {
        "calls": 5,
        "errors": 1,
        "decided_by": {"model": 2, "rule": 1, "no_answer": 1},
        "decisions": {"allow": 1, "deny": 2, "escalate": 1},
        "model_stop_reasons": {"end_turn": 2, "refusal": 1},
        "models": {"widget-mini": 3},
        "tokens": {"input_tokens": MILLION, "output_tokens": 10},
        "cost_usd_estimate": 0.1,
        # the waits of the calls a model was asked about: not the rule's, not the error's
        "model_seconds_p50": 1.2,
        "model_seconds_p95": 2.0,
        "model_seconds_max": 2.0,
    }
    assert json.dumps(summary)
    assert summarize([])["model_seconds_max"] == 0.0


if __name__ == "__main__":
    from agent_app.tests import run_cov_test

    run_cov_test(
        __file__,
        "agent_app.devtools.gate_evaluation",
        preview=False,
    )
