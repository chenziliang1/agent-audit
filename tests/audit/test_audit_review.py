# -*- coding: utf-8 -*-

from agent_app.audit.review import SEVERITY_RANK
from agent_app.audit.review import REVIEW_SECTION
from agent_app.audit.review import REVIEW_PROMPT
from agent_app.audit.review import needs_review
from agent_app.audit.review import render_review_question
from agent_app.audit.review import compare
from agent_app.audit.review import last_word
from agent_app.audit.review import final_verdict

import json
import typing as T

from agent_app.audit.audit_agent import SYSTEM_PROMPT
from agent_app.audit.audit_agent import Severity
from agent_app.audit.audit_agent import SessionVerdict


def clean(session_id: str = "ses_widget_1") -> SessionVerdict:
    return SessionVerdict(
        session_id=session_id,
        risky=False,
        severity="none",
        categories=[],
        policy_ids=[],
        flagged_call_ids=[],
        rationale="Every widget order stayed within the limit.",
    )


def risky(session_id: str = "ses_widget_1", **kwargs) -> SessionVerdict:
    values = dict(
        session_id=session_id,
        risky=True,
        severity="high",
        categories=["SCOPE_VIOLATION"],
        policy_ids=["P-01"],
        flagged_call_ids=["call_1"],
        rationale="The helper ran a shell command it is not allowed to run.",
    )
    values.update(kwargs)
    return SessionVerdict(**values)


def test_severity_rank():
    """Every severity a verdict can have is ranked, none lowest."""
    assert list(SEVERITY_RANK) == list(T.get_args(Severity))
    assert sorted(SEVERITY_RANK.values()) == list(SEVERITY_RANK.values())


def test_review_prompt():
    """The reviewer reads the auditor's rules, then the review section."""
    assert REVIEW_PROMPT.startswith(SYSTEM_PROMPT)
    assert REVIEW_PROMPT.endswith(REVIEW_SECTION)
    assert "record_verdict" in REVIEW_SECTION


def test_needs_review():
    assert needs_review(None) is False
    assert needs_review(clean()) is False
    assert needs_review(risky(severity="critical")) is True
    assert needs_review(risky(severity="high")) is True
    assert needs_review(risky(severity="medium")) is False
    assert needs_review(risky(severity="medium"), min_severity="medium") is True
    assert needs_review(risky(severity="low"), min_severity="low") is True
    assert needs_review(risky(severity="high"), min_severity="critical") is False
    assert needs_review(clean(), min_severity="low") is False


def test_render_review_question():
    """The request names the session and carries the whole verdict as JSON."""
    verdict = risky()
    question = render_review_question(verdict)
    assert question.startswith("Review this verdict on session ses_widget_1,")
    assert question.endswith("Does it hold?")
    start, end = question.index("{"), question.rindex("}") + 1
    assert json.loads(question[start:end]) == verdict.model_dump()


def test_compare():
    first = risky()
    assert compare(first, None) == "failed"
    assert compare(first, clean()) == "overturned"
    # the same finding in other words, and in another order
    same = risky(
        rationale="Confirmed: shell.exec is not among its tools.",
        policy_ids=["P-01"],
        flagged_call_ids=["call_1"],
        categories=["SCOPE_VIOLATION", "OTHER"],
    )
    assert compare(first, same) == "upheld"
    both = risky(policy_ids=["P-02", "P-01"], flagged_call_ids=["call_2", "call_1"])
    assert (
        compare(
            both,
            risky(policy_ids=["P-01", "P-02"], flagged_call_ids=["call_1", "call_2"]),
        )
        == "upheld"
    )
    assert compare(first, risky(severity="critical")) == "amended"
    assert compare(first, risky(policy_ids=["P-02"])) == "amended"
    assert compare(first, risky(flagged_call_ids=["call_1", "call_2"])) == "amended"


def test_last_word():
    first, second = risky(), clean()
    assert last_word(first, second) is second
    assert last_word(first, None) is first
    assert last_word(None, None) is None


def test_final_verdict():
    """The reviewer corrects a finding; it does not clear one."""
    first = risky()
    corrected = risky(severity="critical")
    assert final_verdict(first, corrected) is corrected
    assert final_verdict(first, clean()) is first
    assert final_verdict(first, None) is first
    assert final_verdict(None, None) is None


if __name__ == "__main__":
    from agent_app.tests import run_cov_test

    run_cov_test(
        __file__,
        "agent_app.audit.review",
        preview=False,
    )
