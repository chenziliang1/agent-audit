# -*- coding: utf-8 -*-

"""
Run the batch audit of :mod:`~agent_app.audit.batch` on this machine
(``mise run batch-audit``): the two agents built by the runtime's own
``make_agent``, an ``AuditMcp`` server over the audit data, and a store in a
local file.

Every run continues where the last one stopped: it audits the sessions the
store has no record of, oldest first, up to ``--limit`` sessions and
``--max-cost`` dollars, and puts the verdicts at or above ``--min-severity``
to the reviewer. So the task can be run by hand or by any timer. With
``--report`` it audits nothing and prints what the store holds.

The layer below does the work; this module only gives it real agents. Each
agent gets a conversation of its own per session, as in an evaluation run.
"""

from __future__ import annotations

import typing as T
import json
import time
import datetime
from pathlib import Path

from ..audit.audit_agent import SessionVerdict
from ..audit.audit_agent import VerdictLog
from ..audit.batch import AuditRecord
from ..audit.batch import Judgement
from ..audit.batch import list_findings
from ..audit.review import render_review_question
from .evaluation import SessionRun
from .evaluation import audit_session

VERDICTS_FILE = "verdicts.jsonl"


def to_judgement(run: SessionRun) -> Judgement:
    """
    What the batch keeps of one conversation: the verdict on the session it
    was about, whether the model refused or the run raised, the models that
    answered (each once), and the cost.
    """
    return Judgement(
        verdict=run.verdict,
        refused=run.refused,
        error=run.error,
        models=list(dict.fromkeys(run.models)),
        cost_usd=round(run.cost_usd, 6),
    )


def review_session(
    first: SessionVerdict,
    make_reviewer: T.Callable[[VerdictLog], T.Any],
    clock: T.Callable[[], float] = time.monotonic,
) -> SessionRun:
    """
    Put ``first`` to the reviewer in a conversation of its own.
    ``make_reviewer`` builds a new reviewing agent whose ``record_verdict``
    tool writes to the log it is given; the run's verdict is the reviewer's.
    """
    return audit_session(
        first.session_id,
        make_reviewer,
        clock=clock,
        question=render_review_question(first),
    )


def render_store(records: list[AuditRecord]) -> str:
    """
    What a store holds, as text: one line of totals, then one line per finding
    a person has to look at (:func:`~agent_app.audit.batch.list_findings`),
    saying what the review did to it.
    """
    found = list_findings(records)
    risky = [record for record in found if record.final is not None]
    cost = sum(record.cost_usd for record in records)
    lines = [
        f"{len(records)} sessions audited, {len(risky)} stand as risky, "
        f"{len(found) - len(risky)} without a verdict, about ${cost:.2f} spent"
    ]
    for record in found:
        verdict = record.final
        if verdict is None:
            why = "refused" if record.first.refused else "none recorded"
            lines.append(f"{record.session_id}  no verdict  {why}")
        else:
            lines.append(
                f"{record.session_id}  {verdict.severity:<8}  {record.outcome:<12}  "
                f"{', '.join(verdict.policy_ids)}  "
                f"{len(verdict.flagged_call_ids)} calls flagged"
            )
    return "\n".join(lines) + "\n"


def utc_now() -> str:
    """
    The current time, ISO 8601 UTC, to the second.
    """
    now = datetime.datetime.now(datetime.timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%SZ")


def main(argv: list[str] | None = None) -> None:  # pragma: no cover
    """
    The ``batch-audit`` task. Not covered by unit tests: it starts a server and
    calls the model. Everything it calls is.
    """
    import argparse
    import multiprocessing

    from ..paths import path_enum
    from ..one.api import one
    from ..audit.audit_agent import SYSTEM_PROMPT
    from ..audit.batch import JsonlVerdictStore
    from ..audit.batch import run_batch
    from ..audit.review import REVIEW_PROMPT
    from ..audit.store import load_audit_store
    from ..runtimes.audit_agent import make_agent
    from .audit_data import sync_audit_data
    from .evaluation import serve_mcp
    from .evaluation import wait_for_port

    parser = argparse.ArgumentParser(description=main.__doc__)
    # fmt: off
    parser.add_argument("--name", default="default", help="the store's directory name under tmp/batch/; an existing store is continued")
    parser.add_argument("--max-cost", type=float, default=None, help="required for a run: stop starting sessions once this run is estimated to have cost this many US dollars")
    parser.add_argument("--report", action="store_true", help="audit nothing: print what the store holds, the findings a person has to look at first")
    parser.add_argument("--limit", type=int, default=None, help="audit at most this many sessions in this run; default: every session without a record")
    parser.add_argument("--min-severity", default="high", choices=["low", "medium", "high", "critical"], help="the lowest severity whose verdicts the second agent reviews")
    parser.add_argument("--source", type=Path, default=None, help="a dataset's output directory; default: the data bundled with the package. Its labels/ is never opened")
    parser.add_argument("--workers", type=int, default=4, help="sessions at a time")
    parser.add_argument("--port", type=int, default=18738, help="local port of this run's MCP server")
    # fmt: on
    args = parser.parse_args(argv)

    dir_store = path_enum.dir_batch / args.name
    store = JsonlVerdictStore(dir_store / VERDICTS_FILE)
    if args.report:
        print(render_store(store.records()), end="")
        return
    if args.max_cost is None:
        parser.error("--max-cost is required for a run")
    dir_store.mkdir(parents=True, exist_ok=True)
    if args.source is None:
        dir_data = path_enum.dir_audit_data
        audit_store = load_audit_store(dir_data)
    else:
        dir_data = dir_store / "data"
        audit_store = sync_audit_data(args.source, dir_data)
    model_id = one.config.audit_agent_model_id
    fallback_model_id = one.config.audit_agent_fallback_model_id
    api_key = one.config.anthropic_api_key
    mcp_url = f"http://127.0.0.1:{args.port}/mcp"

    def make(system_prompt: str) -> T.Callable[[VerdictLog], T.Any]:
        return lambda log: make_agent(
            model_id=model_id,
            api_key=api_key,
            mcp_url=mcp_url,
            log=log,
            fallback_model_id=fallback_model_id,
            system_prompt=system_prompt,
        )

    make_auditor = make(SYSTEM_PROMPT)
    make_reviewer = make(REVIEW_PROMPT)

    print(f"Store {store.path}, data {dir_data}, model {model_id}")
    server = multiprocessing.Process(
        target=serve_mcp, args=(dir_data, args.port), daemon=True
    )
    server.start()
    try:
        wait_for_port(args.port)
        report = run_batch(
            session_ids=list(audit_store.sessions),
            audit=lambda sid: to_judgement(audit_session(sid, make_auditor)),
            review=lambda first: to_judgement(review_session(first, make_reviewer)),
            store=store,
            now=utc_now,
            max_cost_usd=args.max_cost,
            limit=args.limit,
            min_severity=args.min_severity,
            workers=args.workers,
        )
    finally:
        server.terminate()
    print(json.dumps(report.model_dump(), indent=2))
