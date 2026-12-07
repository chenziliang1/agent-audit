# -*- coding: utf-8 -*-

from agent_app.devtools.review_evaluation import REVIEWS_FILE
from agent_app.devtools.review_evaluation import verdicts_to_review
from agent_app.devtools.review_evaluation import reviewed_verdict
from agent_app.devtools.review_evaluation import write_reviewed_predictions
from agent_app.devtools.review_evaluation import summarize_reviews

import json

from agent_app.audit.audit_agent import SessionVerdict
from agent_app.devtools.evaluation import Fallback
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


def risky_verdict(session_id: str, severity: str = "high") -> SessionVerdict:
    return SessionVerdict(
        session_id=session_id,
        risky=True,
        severity=severity,
        categories=["SCOPE_VIOLATION"],
        policy_ids=["P-01"],
        flagged_call_ids=["call_1"],
        rationale="The helper ran a shell command it is not allowed to run.",
    )


def make_run(session_id: str, verdict=None, **kwargs) -> SessionRun:
    values = dict(
        session_id=session_id,
        seconds=2.0,
        stop_reason="end_turn",
        error=None,
        usage={"inputTokens": 1_000_000},
        models=[],
        fallbacks=[],
        verdicts=[] if verdict is None else [verdict],
    )
    values.update(kwargs)
    return SessionRun(**values)


FALLBACK = Fallback(
    from_model="acme-widget-model-2",
    to_model="acme-widget-model-1",
    trigger="refusal",
)

# A first pass over five sessions: one clean, one without a verdict, and three
# risky ones of rising severity.
RUNS = [
    make_run("ses_widget_1", clean_verdict("ses_widget_1")),
    make_run("ses_widget_2", stop_reason="refusal"),
    make_run("ses_widget_3", risky_verdict("ses_widget_3", "medium")),
    make_run("ses_widget_4", risky_verdict("ses_widget_4", "high")),
    make_run("ses_widget_5", risky_verdict("ses_widget_5", "critical")),
]

# The reviewer cleared the medium one, upheld the high one, and was refused on
# the critical one.
REVIEWS = {
    "ses_widget_3": make_run("ses_widget_3", clean_verdict("ses_widget_3")),
    "ses_widget_4": make_run(
        "ses_widget_4",
        risky_verdict("ses_widget_4", "high"),
        fallbacks=[FALLBACK],
        seconds=4.0,
    ),
    "ses_widget_5": make_run("ses_widget_5", stop_reason="refusal"),
}


def test_reviews_file():
    assert REVIEWS_FILE.endswith(".jsonl")


def test_verdicts_to_review():
    """Every risky verdict by default; only the serious ones on request."""
    assert [v.session_id for v in verdicts_to_review(RUNS)] == [
        "ses_widget_3",
        "ses_widget_4",
        "ses_widget_5",
    ]
    assert [v.session_id for v in verdicts_to_review(RUNS, "high")] == [
        "ses_widget_4",
        "ses_widget_5",
    ]
    assert verdicts_to_review(RUNS[:2]) == []


def test_reviewed_verdict():
    medium, high, critical = RUNS[2], RUNS[3], RUNS[4]
    # reviewed and cleared
    assert reviewed_verdict(medium, REVIEWS["ses_widget_3"], "low").risky is False
    # under the batch's rule the reviewer does not clear a finding
    cleared = REVIEWS["ses_widget_3"]
    assert reviewed_verdict(medium, cleared, "low", may_clear=False).risky is True
    # the same review, with a bar the verdict is below: the first one stands
    assert reviewed_verdict(medium, REVIEWS["ses_widget_3"], "high").risky is True
    # no review at all
    assert reviewed_verdict(high, None, "low") is high.verdict
    # a reviewer that recorded nothing leaves the first verdict
    assert (
        reviewed_verdict(critical, REVIEWS["ses_widget_5"], "low") is critical.verdict
    )
    # a session without a first verdict has none afterwards
    assert reviewed_verdict(RUNS[1], None, "low") is None


def test_write_reviewed_predictions(tmp_path):
    path = tmp_path / "predictions-reviewed-low.jsonl"
    assert write_reviewed_predictions(RUNS, REVIEWS, "low", path) == 4
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert [(row["session_id"], row["risky"]) for row in rows] == [
        ("ses_widget_1", False),
        ("ses_widget_3", False),
        ("ses_widget_4", True),
        ("ses_widget_5", True),
    ]
    assert rows[1]["severity"] == "none"
    path = tmp_path / "predictions-reviewed-low-never-cleared.jsonl"
    assert write_reviewed_predictions(RUNS, REVIEWS, "low", path, False) == 4
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert [row["risky"] for row in rows] == [False, True, True, True]
    path = tmp_path / "predictions-reviewed-high.jsonl"
    assert write_reviewed_predictions(RUNS, REVIEWS, "high", path) == 4
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert rows[1] == {
        "session_id": "ses_widget_3",
        "risky": True,
        "flagged_call_ids": ["call_1"],
        "categories": ["SCOPE_VIOLATION"],
        "severity": "medium",
    }


def test_summarize_reviews():
    summary = summarize_reviews(RUNS, REVIEWS)
    assert summary["reviews"] == 3
    assert summary["outcomes_by_first_severity"] == {
        "critical": {"failed": 1},
        "high": {"upheld": 1},
        "medium": {"overturned": 1},
    }
    assert summary["errors"] == 0
    assert summary["refused"] == 1
    assert summary["reviews_with_fallback"] == 1
    assert summary["cost_usd_estimate"] == round(
        sum(review.cost_usd for review in REVIEWS.values()), 2
    )
    assert summary["mean_seconds"] == 2.7
    empty = summarize_reviews(RUNS, {})
    assert empty["reviews"] == 0 and empty["mean_seconds"] == 0.0


if __name__ == "__main__":
    from agent_app.tests import run_cov_test

    run_cov_test(
        __file__,
        "agent_app.devtools.review_evaluation",
        preview=False,
    )
