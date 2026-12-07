# -*- coding: utf-8 -*-

"""
The batch audit, in plain Python: audit the sessions nobody has audited yet,
give the serious findings to a second agent, and keep what both concluded.

One run of :func:`run_batch` is made to be repeated on a timer: it asks the
store which sessions already have a record, audits the oldest of the others up
to a limit and a budget, and stores each record as soon as it exists, so a run
that is stopped loses nothing and the next one continues.

Two agents take part, each as a function: the auditor (:data:`Auditor`), asked
about a session, and the reviewer (:data:`Reviewer`), asked about a verdict of
the auditor (:mod:`~agent_app.audit.review`). No agent framework is imported here, so the
whole flow is tested with two fake functions.
"""

from __future__ import annotations

import typing as T
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pydantic import BaseModel
from pydantic import Field

from .audit_agent import Severity
from .audit_agent import SessionVerdict
from .review import SEVERITY_RANK
from .review import ReviewOutcome
from .review import compare
from .review import final_verdict
from .review import needs_review


class Judgement(BaseModel):
    """
    What one agent concluded in one conversation, and what the conversation
    took.
    """

    # fmt: off
    verdict: SessionVerdict | None = Field(description="The verdict it recorded on the session; None when it recorded none.")
    refused: bool = Field(default=False, description="True when the model declined to answer.")
    error: str | None = Field(default=None, description="The exception, when the conversation raised.")
    models: list[str] = Field(default_factory=list, description="The models that answered, in the order first used.")
    cost_usd: float = Field(default=0.0, description="What the conversation cost, estimated.")
    # fmt: on


class AuditRecord(BaseModel):
    """
    What is kept for one audited session: the first agent's judgement, the
    reviewer's when there was a review, and what the review did.
    """

    # fmt: off
    session_id: str = Field(description="The audited session.")
    audited_at: str = Field(description="When the record was made, ISO 8601 UTC.")
    first: Judgement = Field(description="The auditor's judgement.")
    review: Judgement | None = Field(default=None, description="The reviewer's judgement; None when the verdict was not reviewed.")
    outcome: ReviewOutcome = Field(description="What the review did to the first verdict.")
    # fmt: on

    @property
    def final(self) -> SessionVerdict | None:
        """
        The verdict that stands (:func:`~agent_app.audit.review.final_verdict`):
        the reviewer's correction when it made one, otherwise the auditor's,
        also when the reviewer would have cleared it. None when nobody recorded
        one: such a session needs a person.
        """
        second = self.review.verdict if self.review is not None else None
        return final_verdict(self.first.verdict, second)

    @property
    def cost_usd(self) -> float:
        """
        What both conversations cost together.
        """
        review = self.review.cost_usd if self.review is not None else 0.0
        return self.first.cost_usd + review


#: The first agent as the batch sees it: a session ID in, its judgement out.
Auditor = T.Callable[[str], Judgement]

#: The second agent as the batch sees it: the auditor's verdict in, its own
#: judgement out.
Reviewer = T.Callable[[SessionVerdict], Judgement]


class VerdictStore(T.Protocol):
    """
    Where the records are kept between runs.
    """

    def session_ids(self) -> set[str]:
        """The sessions that have a record."""

    def put(self, record: AuditRecord) -> None:
        """Keep ``record``; a record of the same session is replaced."""

    def records(self) -> list[AuditRecord]:
        """Every record, one per session."""


class JsonlVerdictStore:
    """
    A :class:`VerdictStore` in one local file, one record per line. A record
    put again is appended, and the last line of a session wins when the file
    is read. Safe to share between the threads of one process.
    """

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    def _read(self) -> dict[str, AuditRecord]:
        by_session: dict[str, AuditRecord] = {}
        if self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    record = AuditRecord.model_validate_json(line)
                    by_session[record.session_id] = record
        return by_session

    def session_ids(self) -> set[str]:
        with self._lock:
            return set(self._read())

    def put(self, record: AuditRecord) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(record.model_dump_json() + "\n")

    def records(self) -> list[AuditRecord]:
        with self._lock:
            return list(self._read().values())


class BatchReport(BaseModel):
    """
    What one run of the batch did.
    """

    # fmt: off
    pending: int = Field(description="Sessions without a record when the run began.")
    audited: int = Field(description="Sessions audited and stored in this run.")
    risky: int = Field(description="Of those, how many stand as risky after any review.")
    reviewed: int = Field(description="Verdicts put to the reviewer.")
    outcomes: dict[str, int] = Field(description="How many records ended with each review outcome.")
    without_verdict: int = Field(description="Sessions stored without a verdict: the auditor refused or recorded none. They need a person.")
    errors: int = Field(description="Sessions whose audit raised. They are not stored, so the next run audits them again.")
    not_started: int = Field(description="Pending sessions this run did not reach: the limit or the budget came first.")
    cost_usd: float = Field(description="What the run cost, estimated.")
    # fmt: on


def list_findings(records: list[AuditRecord]) -> list[AuditRecord]:
    """
    The records a person has to look at, most urgent first: the sessions that
    stand as risky, the worst severity first and the oldest record first
    within a severity, then the sessions nobody recorded a verdict on. A
    finding the reviewer would have cleared is among them, with the outcome
    ``overturned``.
    """
    risky = [r for r in records if r.final is not None and r.final.risky]
    risky.sort(key=lambda r: (-SEVERITY_RANK[r.final.severity], r.audited_at))
    silent = [r for r in records if r.final is None]
    silent.sort(key=lambda r: r.audited_at)
    return risky + silent


def pick_pending(
    session_ids: list[str],
    stored: set[str],
    limit: int | None,
) -> tuple[list[str], int]:
    """
    The sessions of ``session_ids`` to audit in this run: those not in
    ``stored``, in the order given (the store's sessions are oldest first), at
    most ``limit`` of them.

    :returns: those sessions, and how many were pending in all.
    """
    pending = [session_id for session_id in session_ids if session_id not in stored]
    picked = pending if limit is None else pending[:limit]
    return picked, len(pending)


def audit_one(
    session_id: str,
    audit: Auditor,
    review: Reviewer,
    min_severity: Severity,
    now: T.Callable[[], str],
) -> AuditRecord:
    """
    Audit ``session_id``, and put the verdict to the reviewer when it is risky
    and at least ``min_severity``.

    :param now: the current time as an ISO 8601 string.
    """
    first = audit(session_id)
    if not needs_review(first.verdict, min_severity):
        return AuditRecord(
            session_id=session_id,
            audited_at=now(),
            first=first,
            outcome="not_reviewed",
        )
    second = review(first.verdict)
    return AuditRecord(
        session_id=session_id,
        audited_at=now(),
        first=first,
        review=second,
        outcome=compare(first.verdict, second.verdict),
    )


def run_batch(
    session_ids: list[str],
    audit: Auditor,
    review: Reviewer,
    store: VerdictStore,
    now: T.Callable[[], str],
    max_cost_usd: float,
    limit: int | None = None,
    min_severity: Severity = "high",
    workers: int = 4,
    report: T.Callable[[str], None] = print,
) -> BatchReport:
    """
    One run of the batch over ``session_ids``, the sessions that exist, oldest
    first: audit those ``store`` has no record of, ``workers`` at a time, and
    store each record when it is made.

    A session whose audit raised is not stored, so the next run tries it
    again. One the auditor refused, or answered without a verdict, is stored:
    asking again every run would pay for the same silence, and the record
    says a person has to look.

    :param now: the current time as an ISO 8601 string.
    :param max_cost_usd: stop starting sessions once this run is estimated to
        have cost this much. Sessions already started finish, so the budget is
        passed by at most ``workers`` sessions.
    :param limit: audit at most this many sessions; None for all that are
        pending.
    :param min_severity: the lowest severity whose verdicts are reviewed.
    """
    picked, pending = pick_pending(session_ids, store.session_ids(), limit)
    lock = threading.Lock()
    state = {"spent": 0.0, "errors": 0}
    done: list[AuditRecord] = []
    report(f"{pending} sessions without a record, auditing {len(picked)}")

    def work(session_id: str) -> None:
        with lock:
            if state["spent"] >= max_cost_usd:
                return
        record = audit_one(session_id, audit, review, min_severity, now)
        with lock:
            state["spent"] += record.cost_usd
            if record.first.error is not None:
                state["errors"] += 1
                return
            store.put(record)
            done.append(record)
            if len(done) % 25 == 0:
                report(f"{len(done)} audited, about ${state['spent']:.2f} spent")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(work, picked))
    return BatchReport(
        pending=pending,
        audited=len(done),
        risky=sum(1 for r in done if r.final is not None and r.final.risky),
        reviewed=sum(1 for r in done if r.review is not None),
        outcomes=dict(Counter(r.outcome for r in done)),
        without_verdict=sum(1 for r in done if r.final is None),
        errors=state["errors"],
        not_started=pending - len(done) - state["errors"],
        cost_usd=round(state["spent"], 4),
    )
