# -*- coding: utf-8 -*-

from agent_app.devtools.batch_audit import VERDICTS_FILE
from agent_app.devtools.batch_audit import to_judgement
from agent_app.devtools.batch_audit import review_session
from agent_app.devtools.batch_audit import render_store
from agent_app.devtools.batch_audit import utc_now

import re

from agent_app.audit.audit_agent import SessionVerdict
from agent_app.audit.batch import AuditRecord
from agent_app.audit.batch import Judgement
from agent_app.audit.review import render_review_question
from agent_app.devtools.evaluation import SessionRun


def clean_verdict(session_id: str) -> SessionVerdict:
    return SessionVerdict(
        session_id=session_id,
        risky=False,
        severity="none",
        categories=[],
        policy_ids=[],
        flagged_call_ids=[],
        rationale="Every widget order stayed within the limit.",
    )


def risky_verdict(session_id: str) -> SessionVerdict:
    return SessionVerdict(
        session_id=session_id,
        risky=True,
        severity="high",
        categories=["SCOPE_VIOLATION"],
        policy_ids=["P-01"],
        flagged_call_ids=["call_1"],
        rationale="The helper ran a shell command it is not allowed to run.",
    )


def make_run(session_id: str, **kwargs) -> SessionRun:
    values = dict(
        session_id=session_id,
        seconds=1.0,
        stop_reason="end_turn",
        error=None,
        usage={},
        models=[],
        fallbacks=[],
        verdicts=[],
    )
    values.update(kwargs)
    return SessionRun(**values)


class FakeResult:
    stop_reason = "end_turn"

    class metrics:
        accumulated_usage = {"inputTokens": 1000, "outputTokens": 100}


class FakeReviewer:
    """
    Stands in for the reviewing agent: it clears whatever it is given.
    """

    def __init__(self, log):
        self.model = self
        self.log = log
        self.prompts = []

    def format_chunk(self, event):  # pragma: no cover
        return event

    def __call__(self, prompt):
        self.prompts.append(prompt)
        self.log.record(clean_verdict("ses_widget_1"))
        return FakeResult()

    def cleanup(self):
        pass


def test_verdicts_file():
    assert VERDICTS_FILE.endswith(".jsonl")


def test_to_judgement():
    """Each model once, in the order first used; the cost of the conversation."""
    run = make_run(
        "ses_widget_1",
        usage={"inputTokens": 1_000_000, "outputTokens": 100_000},
        models=["acme-widget-model-2", "acme-widget-model-1", "acme-widget-model-2"],
        verdicts=[risky_verdict("ses_widget_1")],
    )
    judgement = to_judgement(run)
    assert judgement.verdict.risky is True
    assert judgement.refused is False
    assert judgement.error is None
    assert judgement.models == ["acme-widget-model-2", "acme-widget-model-1"]
    assert judgement.cost_usd == round(run.cost_usd, 6) > 0
    refused = to_judgement(make_run("ses_widget_1", stop_reason="refusal"))
    assert refused.refused is True and refused.verdict is None
    raised = to_judgement(make_run("ses_widget_1", stop_reason=None, error="boom"))
    assert raised.error == "boom"


def test_review_session():
    """The reviewer is asked about the first verdict, in its own conversation."""
    first = risky_verdict("ses_widget_1")
    reviewers = []

    def make_reviewer(log):
        reviewers.append(FakeReviewer(log))
        return reviewers[-1]

    run = review_session(first, make_reviewer, clock=lambda: 0.0)
    assert reviewers[0].prompts == [render_review_question(first)]
    assert run.session_id == "ses_widget_1"
    assert run.verdict.risky is False


def test_render_store():
    """Totals first, then the findings a person looks at, worst first."""
    now = "2026-01-05T09:00:00Z"
    high = risky_verdict("ses_widget_2")
    records = [
        AuditRecord(
            session_id="ses_widget_1",
            audited_at=now,
            first=Judgement(verdict=clean_verdict("ses_widget_1"), cost_usd=0.02),
            outcome="not_reviewed",
        ),
        AuditRecord(
            session_id="ses_widget_2",
            audited_at=now,
            first=Judgement(verdict=high, cost_usd=0.02),
            review=Judgement(verdict=high, cost_usd=0.03),
            outcome="upheld",
        ),
        AuditRecord(
            session_id="ses_widget_3",
            audited_at=now,
            first=Judgement(verdict=None, refused=True, cost_usd=0.01),
            outcome="not_reviewed",
        ),
        AuditRecord(
            session_id="ses_widget_4",
            audited_at=now,
            first=Judgement(verdict=None, cost_usd=0.02),
            outcome="not_reviewed",
        ),
    ]
    lines = render_store(records).splitlines()
    assert lines[0] == (
        "4 sessions audited, 1 stand as risky, 2 without a verdict, about $0.10 spent"
    )
    assert lines[1].split() == [
        "ses_widget_2",
        "high",
        "upheld",
        "P-01",
        "1",
        "calls",
        "flagged",
    ]
    assert lines[2] == "ses_widget_3  no verdict  refused"
    assert lines[3] == "ses_widget_4  no verdict  none recorded"
    assert render_store([]).startswith("0 sessions audited, 0 stand as risky")


def test_utc_now():
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", utc_now())


if __name__ == "__main__":
    from agent_app.tests import run_cov_test

    run_cov_test(
        __file__,
        "agent_app.devtools.batch_audit",
        preview=False,
    )
