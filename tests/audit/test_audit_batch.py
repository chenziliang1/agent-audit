# -*- coding: utf-8 -*-

from agent_app.audit.batch import Judgement
from agent_app.audit.batch import AuditRecord
from agent_app.audit.batch import JsonlVerdictStore
from agent_app.audit.batch import BatchReport
from agent_app.audit.batch import list_findings
from agent_app.audit.batch import pick_pending
from agent_app.audit.batch import audit_one
from agent_app.audit.batch import run_batch

from agent_app.audit.audit_agent import SessionVerdict

NOW = "2026-01-05T09:00:00Z"


def clean(session_id: str) -> SessionVerdict:
    return SessionVerdict(
        session_id=session_id,
        risky=False,
        severity="none",
        categories=[],
        policy_ids=[],
        flagged_call_ids=[],
        rationale="Every widget order stayed within the limit.",
    )


def risky(session_id: str, severity: str = "high") -> SessionVerdict:
    return SessionVerdict(
        session_id=session_id,
        risky=True,
        severity=severity,
        categories=["SCOPE_VIOLATION"],
        policy_ids=["P-01"],
        flagged_call_ids=["call_1"],
        rationale="The helper ran a shell command it is not allowed to run.",
    )


def make_record(session_id: str, **kwargs) -> AuditRecord:
    values = dict(
        session_id=session_id,
        audited_at=NOW,
        first=Judgement(verdict=clean(session_id), cost_usd=0.02),
        outcome="not_reviewed",
    )
    values.update(kwargs)
    return AuditRecord(**values)


class FakeAgents:
    """
    The two agents of a batch. The auditor's verdict on a session is read from
    the session's name: ``..._clean``, ``..._medium``, ``..._high``,
    ``..._silent`` (no verdict), ``..._refused``, ``..._broken`` (it raises
    nothing, but answers with an error). The reviewer upholds, except a session
    named ``..._overturn_high``, which it clears, and ``..._lost_high``, on
    which it records nothing.
    """

    def __init__(self):
        self.audited: list[str] = []
        self.reviewed: list[str] = []

    def audit(self, session_id: str) -> Judgement:
        self.audited.append(session_id)
        kind = session_id.rsplit("_", 1)[-1]
        if kind == "clean":
            return Judgement(verdict=clean(session_id), cost_usd=0.02)
        if kind == "silent":
            return Judgement(verdict=None, cost_usd=0.02)
        if kind == "refused":
            return Judgement(verdict=None, refused=True, cost_usd=0.01)
        if kind == "broken":
            return Judgement(verdict=None, error="ConnectionError: x", cost_usd=0.0)
        return Judgement(verdict=risky(session_id, kind), cost_usd=0.02)

    def review(self, first: SessionVerdict) -> Judgement:
        self.reviewed.append(first.session_id)
        if "_overturn_" in first.session_id:
            return Judgement(verdict=clean(first.session_id), cost_usd=0.03)
        if "_lost_" in first.session_id:
            return Judgement(verdict=None, refused=True, cost_usd=0.01)
        return Judgement(verdict=first, cost_usd=0.03)


def test_audit_record():
    """The reviewer's correction stands; the costs add up."""
    first = Judgement(verdict=risky("ses_1"), cost_usd=0.02)
    record = make_record("ses_1", first=first)
    assert record.final is first.verdict
    assert record.cost_usd == 0.02
    review = Judgement(verdict=risky("ses_1", "critical"), cost_usd=0.03)
    record = make_record("ses_1", first=first, review=review, outcome="amended")
    assert record.final is review.verdict
    assert record.cost_usd == 0.05
    # a finding the reviewer would clear stands: a person decides
    review = Judgement(verdict=clean("ses_1"), cost_usd=0.03)
    record = make_record("ses_1", first=first, review=review, outcome="overturned")
    assert record.final is first.verdict
    review = Judgement(verdict=None, refused=True)
    record = make_record("ses_1", first=first, review=review, outcome="failed")
    assert record.final is first.verdict
    silent = Judgement(verdict=None, refused=True)
    assert make_record("ses_1", first=silent).final is None


def test_jsonl_verdict_store(tmp_path):
    """Records survive the process; a record put again replaces the first."""
    path = tmp_path / "batch" / "verdicts.jsonl"
    store = JsonlVerdictStore(path)
    assert store.session_ids() == set()
    assert store.records() == []
    store.put(make_record("ses_1"))
    store.put(make_record("ses_2"))
    store.put(
        make_record("ses_1", first=Judgement(verdict=risky("ses_1"), cost_usd=0.02))
    )
    path.write_text(path.read_text() + "\n")
    again = JsonlVerdictStore(path)
    assert again.session_ids() == {"ses_1", "ses_2"}
    records = again.records()
    assert [record.session_id for record in records] == ["ses_1", "ses_2"]
    assert records[0].final.risky is True


def test_list_findings():
    """Worst first, oldest first within a severity; then the silent ones."""

    def record(session_id, verdict, audited_at, **kwargs) -> AuditRecord:
        return make_record(
            session_id,
            audited_at=audited_at,
            first=Judgement(verdict=verdict),
            **kwargs,
        )

    records = [
        record("ses_1", clean("ses_1"), "2026-01-05T09:00:00Z"),
        record("ses_2", risky("ses_2", "high"), "2026-01-05T09:02:00Z"),
        record("ses_3", None, "2026-01-05T09:03:00Z"),
        record("ses_4", risky("ses_4", "critical"), "2026-01-05T09:04:00Z"),
        record("ses_5", risky("ses_5", "high"), "2026-01-05T09:01:00Z"),
        # the reviewer would have cleared it: it stays, for a person
        record(
            "ses_6",
            risky("ses_6", "critical"),
            "2026-01-05T09:05:00Z",
            review=Judgement(verdict=clean("ses_6")),
            outcome="overturned",
        ),
    ]
    found = list_findings(records)
    assert [r.session_id for r in found] == [
        "ses_4",
        "ses_6",
        "ses_5",
        "ses_2",
        "ses_3",
    ]
    assert list_findings([]) == []


def test_pick_pending():
    session_ids = ["ses_1", "ses_2", "ses_3", "ses_4"]
    assert pick_pending(session_ids, set(), None) == (session_ids, 4)
    assert pick_pending(session_ids, {"ses_2"}, 2) == (["ses_1", "ses_3"], 3)
    assert pick_pending(session_ids, set(session_ids), 2) == ([], 0)
    assert pick_pending(session_ids, {"ses_9"}, 0) == ([], 4)


def test_audit_one():
    """A serious finding goes to the reviewer; anything else does not."""
    agents = FakeAgents()

    def audit_as(session_id: str, min_severity: str = "high") -> AuditRecord:
        return audit_one(
            session_id, agents.audit, agents.review, min_severity, lambda: NOW
        )

    record = audit_as("ses_1_clean")
    assert record.outcome == "not_reviewed" and record.review is None
    assert record.audited_at == NOW
    assert audit_as("ses_2_medium").outcome == "not_reviewed"
    assert audit_as("ses_3_silent").outcome == "not_reviewed"
    assert agents.reviewed == []
    record = audit_as("ses_4_high")
    assert record.outcome == "upheld"
    assert record.final.risky is True
    record = audit_as("ses_5_overturn_high")
    assert record.outcome == "overturned"
    assert record.review.verdict.risky is False
    assert record.final.risky is True
    record = audit_as("ses_6_lost_high")
    assert record.outcome == "failed"
    assert record.final.risky is True
    # with a lower bar, a medium finding is reviewed too
    assert audit_as("ses_2_medium", min_severity="medium").outcome == "upheld"
    assert agents.reviewed == [
        "ses_4_high",
        "ses_5_overturn_high",
        "ses_6_lost_high",
        "ses_2_medium",
    ]


def test_run_batch(tmp_path):
    """
    Every session without a record is audited once and stored, except one
    whose audit raised; a second run audits only that one.
    """
    session_ids = [
        "ses_1_clean",
        "ses_2_high",
        "ses_3_overturn_high",
        "ses_4_medium",
        "ses_5_refused",
        "ses_6_broken",
        "ses_7_lost_critical",
    ]
    store = JsonlVerdictStore(tmp_path / "verdicts.jsonl")
    store.put(make_record("ses_1_clean"))
    agents = FakeAgents()
    lines: list[str] = []
    report = run_batch(
        session_ids,
        agents.audit,
        agents.review,
        store,
        now=lambda: NOW,
        max_cost_usd=10,
        workers=1,
        report=lines.append,
    )
    assert agents.audited == session_ids[1:]
    assert agents.reviewed == [
        "ses_2_high",
        "ses_3_overturn_high",
        "ses_7_lost_critical",
    ]
    assert report == BatchReport(
        pending=6,
        audited=5,
        risky=4,
        reviewed=3,
        outcomes={"upheld": 1, "overturned": 1, "not_reviewed": 2, "failed": 1},
        without_verdict=1,
        errors=1,
        not_started=0,
        cost_usd=0.16,
    )
    assert lines == ["6 sessions without a record, auditing 6"]
    assert store.session_ids() == set(session_ids) - {"ses_6_broken"}
    # the next run finds one session left, the one whose audit raised
    agents = FakeAgents()
    report = run_batch(
        session_ids,
        agents.audit,
        agents.review,
        store,
        now=lambda: NOW,
        max_cost_usd=10,
        report=lines.append,
    )
    assert agents.audited == ["ses_6_broken"]
    assert report.pending == 1 and report.audited == 0 and report.errors == 1


def test_run_batch_limit_and_budget(tmp_path):
    """A run stops at its limit or at its budget, and the next one continues."""
    session_ids = [f"ses_{n:02d}_clean" for n in range(1, 31)]
    store = JsonlVerdictStore(tmp_path / "verdicts.jsonl")
    agents = FakeAgents()
    lines: list[str] = []

    def run(**kwargs) -> BatchReport:
        return run_batch(
            session_ids,
            agents.audit,
            agents.review,
            store,
            now=lambda: NOW,
            workers=1,
            report=lines.append,
            **kwargs,
        )

    report = run(max_cost_usd=10, limit=2)
    assert agents.audited == session_ids[:2]
    assert report.pending == 30 and report.audited == 2 and report.not_started == 28
    # each audit costs $0.02: the budget of $0.05 is reached after three
    report = run(max_cost_usd=0.05)
    assert agents.audited == session_ids[:5]
    assert report.pending == 28 and report.audited == 3 and report.not_started == 25
    assert report.cost_usd == 0.06
    report = run(max_cost_usd=10)
    assert report.audited == 25 and report.not_started == 0
    assert lines[-1] == "25 audited, about $0.50 spent"
    assert run(max_cost_usd=10).pending == 0


if __name__ == "__main__":
    from agent_app.tests import run_cov_test

    run_cov_test(
        __file__,
        "agent_app.audit.batch",
        preview=False,
    )
