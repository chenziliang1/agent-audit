# -*- coding: utf-8 -*-

"""
Measure the second reader: put the risky verdicts of a finished ``eval-run``
to the reviewing agent, one conversation each
(``mise run review-eval-run``).

The first pass is not repeated. The run's ``runs.jsonl`` already holds what the
single agent concluded on every session, so the comparison "one agent, or one
agent and a reviewer" costs only the reviews, and both sides judge the same
first verdicts.

Every risky verdict is reviewed, whatever its severity: the scorer
(:mod:`~agent_app.devtools.review_evaluation_score`) then says what a review
of the serious ones alone would have changed, and what a review of all of them
would. Like the other runners, this module never opens ``labels/``.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from ..audit.audit_agent import Severity
from ..audit.audit_agent import SessionVerdict
from ..audit.review import compare
from ..audit.review import final_verdict
from ..audit.review import last_word
from ..audit.review import needs_review
from .evaluation import SessionRun
from .evaluation import to_prediction

REVIEWS_FILE = "reviews.jsonl"


def verdicts_to_review(
    runs: list[SessionRun],
    min_severity: Severity = "low",
) -> list[SessionVerdict]:
    """
    The verdicts of ``runs`` a reviewer would be given: the risky ones at or
    above ``min_severity``, in the runs' order.
    """
    verdicts = [run.verdict for run in runs]
    return [v for v in verdicts if needs_review(v, min_severity)]


def reviewed_verdict(
    run: SessionRun,
    review: SessionRun | None,
    min_severity: Severity,
    may_clear: bool = True,
) -> SessionVerdict | None:
    """
    The verdict that stands for the session of ``run`` when verdicts at or
    above ``min_severity`` are reviewed: the first agent's, unless this one
    was reviewed and the reviewer recorded one.

    :param review: the reviewer's run on this session, when there is one. It
        is ignored for a verdict below ``min_severity``, which is how one set
        of reviews answers for several thresholds.
    :param may_clear: True when the reviewer has the last word
        (:func:`~agent_app.audit.review.last_word`); False for the batch's rule,
        under which it corrects a finding and never clears one
        (:func:`~agent_app.audit.review.final_verdict`).
    """
    first = run.verdict
    if review is None or not needs_review(first, min_severity):
        return first
    decide = last_word if may_clear else final_verdict
    return decide(first, review.verdict)


def write_reviewed_predictions(
    runs: list[SessionRun],
    reviews: dict[str, SessionRun],
    min_severity: Severity,
    path: Path,
    may_clear: bool = True,
) -> int:
    """
    Write a ``predictions.jsonl`` of the verdicts that stand when verdicts at
    or above ``min_severity`` are reviewed (see :func:`reviewed_verdict`);
    returns how many lines it has.
    """
    lines = []
    for run in runs:
        verdict = reviewed_verdict(
            run, reviews.get(run.session_id), min_severity, may_clear
        )
        if verdict is not None:
            stood = run.model_copy(update={"verdicts": [verdict]})
            lines.append(json.dumps(to_prediction(stood)))
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    return len(lines)


def summarize_reviews(
    runs: list[SessionRun],
    reviews: dict[str, SessionRun],
) -> dict:
    """
    What the reviews did, by the severity of the first verdict, and what they
    took. Only the runs that have a review are counted.
    """
    outcomes: dict[str, Counter] = {}
    reviewed = [run for run in runs if run.session_id in reviews]
    for run in reviewed:
        review = reviews[run.session_id]
        outcome = compare(run.verdict, review.verdict)
        outcomes.setdefault(run.verdict.severity, Counter())[outcome] += 1
    done = [reviews[run.session_id] for run in reviewed]
    return {
        "reviews": len(done),
        "outcomes_by_first_severity": {
            severity: dict(counts) for severity, counts in sorted(outcomes.items())
        },
        "errors": sum(review.error is not None for review in done),
        "refused": sum(review.refused for review in done),
        "reviews_with_fallback": sum(bool(review.fallbacks) for review in done),
        "cost_usd_estimate": round(sum(review.cost_usd for review in done), 2),
        "mean_seconds": round(sum(review.seconds for review in done) / len(done), 1)
        if done
        else 0.0,
    }


def main(argv: list[str] | None = None) -> None:  # pragma: no cover
    """
    The ``review-eval-run`` task. Not covered by unit tests: it starts a server
    and calls the model. Everything it calls is.
    """
    import argparse
    import multiprocessing

    from ..paths import path_enum
    from ..one.api import one
    from ..audit.review import REVIEW_PROMPT
    from ..runtimes.audit_agent import make_agent
    from .batch_audit import review_session
    from .evaluation import RUNS_FILE
    from .evaluation import read_runs
    from .evaluation import run_evaluation
    from .evaluation import serve_mcp
    from .evaluation import wait_for_port

    parser = argparse.ArgumentParser(description=main.__doc__)
    # fmt: off
    parser.add_argument("--name", required=True, help="the directory under tmp/eval/ of a finished eval-run; its reviews are continued")
    parser.add_argument("--max-cost", type=float, required=True, help="stop starting reviews at this estimated cost in US dollars")
    parser.add_argument("--workers", type=int, default=8, help="conversations at a time")
    parser.add_argument("--port", type=int, default=18737, help="local port of this run's MCP server")
    # fmt: on
    args = parser.parse_args(argv)

    dir_run = path_enum.dir_eval / args.name
    runs = list(read_runs(dir_run / RUNS_FILE).values())
    first = {verdict.session_id: verdict for verdict in verdicts_to_review(runs)}
    model_id = one.config.audit_agent_model_id
    fallback_model_id = one.config.audit_agent_fallback_model_id
    api_key = one.config.anthropic_api_key
    mcp_url = f"http://127.0.0.1:{args.port}/mcp"
    print(f"Run {dir_run}: {len(first)} of {len(runs)} verdicts to review")

    server = multiprocessing.Process(
        target=serve_mcp, args=(dir_run / "data", args.port), daemon=True
    )
    server.start()
    try:
        wait_for_port(args.port)

        def review(session_id: str) -> SessionRun:
            return review_session(
                first[session_id],
                lambda log: make_agent(
                    model_id=model_id,
                    api_key=api_key,
                    mcp_url=mcp_url,
                    log=log,
                    fallback_model_id=fallback_model_id,
                    system_prompt=REVIEW_PROMPT,
                ),
            )

        reviews = run_evaluation(
            session_ids=list(first),
            audit=review,
            path_runs=dir_run / REVIEWS_FILE,
            workers=args.workers,
            max_cost_usd=args.max_cost,
        )
    finally:
        server.terminate()
    by_session = {review.session_id: review for review in reviews}
    print(json.dumps(summarize_reviews(runs, by_session), indent=2))
