# -*- coding: utf-8 -*-

"""
Score the single agent against the single agent plus a reviewer
(``mise run review-eval-score``), from a finished ``eval-run`` and the reviews
``review-eval-run`` added to it.

Four sets of verdicts over the same sessions are scored by the dataset's own
``eval/evaluate.py``: the first agent's alone; the ones that stand when the
high and critical verdicts are reviewed and the reviewer has the last word;
the same with every risky verdict reviewed; and the ones the batch audit
keeps, where the reviewer corrects a finding and never clears one. Below them,
each review outcome is counted against the labels: an overturned verdict is a
gain when the session was not risky and a loss when it was.

This module reads ``labels/``; the runner that made the reviews does not.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from ..audit.audit_agent import Severity
from ..audit.audit_agent import SessionVerdict
from ..audit.review import compare
from .evaluation import PREDICTIONS_FILE
from .evaluation import RUNS_FILE
from .evaluation import SESSIONS_FILE
from .evaluation import SessionRun
from .evaluation import read_runs
from .evaluation_score import score_group
from .review_evaluation import REVIEWS_FILE
from .review_evaluation import summarize_reviews
from .review_evaluation import write_reviewed_predictions

SCORES_FILE = "review_scores.txt"

#: The sets of verdicts that are scored: a title, the lowest severity that is
#: reviewed (None: nothing is), and whether the reviewer may clear a finding.
#: The last one is the rule the batch audit keeps.
VARIANTS: list[tuple[str, Severity | None, bool]] = [
    ("the first agent alone", None, True),
    (
        "high and critical verdicts reviewed, the reviewer has the last word",
        "high",
        True,
    ),
    ("every risky verdict reviewed, the reviewer has the last word", "low", True),
    ("high and critical verdicts reviewed, corrected but never cleared", "high", False),
]

#: How many lines of what ``evaluate.py`` prints are kept per variant: the
#: session, call, hard-negative, and severity scores.
HEAD_LINES = 4


def read_session_labels(dir_dataset: Path) -> dict[str, dict]:
    """
    The label of every session of the dataset, by session ID.
    """
    path = dir_dataset / "labels" / "session_labels.jsonl"
    labels = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            label = json.loads(line)
            labels[label["session_id"]] = label
    return labels


def agrees(verdict: SessionVerdict, label: dict) -> dict[str, bool]:
    """
    Where ``verdict`` says what ``label`` says: the severity, the set of
    policies, the set of calls. A session that is not risky by its label has
    severity ``none``, no policy, and no call.
    """
    risky = label["risky"]
    return {
        "severity": verdict.severity == (label["max_severity"] if risky else "none"),
        "policies": set(verdict.policy_ids)
        == set(label["policy_ids"] if risky else []),
        "calls": set(verdict.flagged_call_ids)
        == set(label["risky_call_ids"] if risky else []),
    }


def score_outcomes(
    runs: list[SessionRun],
    reviews: dict[str, SessionRun],
    labels: dict[str, dict],
) -> list[str]:
    """
    Each review outcome against the labels: how many of the reviewed sessions
    are risky by their label, and in how many the severity, the policies, and
    the flagged calls equal the label's, before the review and after it.
    """
    counts: dict[str, Counter] = {}
    for run in runs:
        review = reviews.get(run.session_id)
        if review is None:
            continue
        label = labels[run.session_id]
        count = counts.setdefault(compare(run.verdict, review.verdict), Counter())
        count["reviews"] += 1
        count["risky"] += label["risky"]
        after = review.verdict if review.verdict is not None else run.verdict
        for when, verdict in (("before", run.verdict), ("after", after)):
            for what, same in agrees(verdict, label).items():
                count[f"{what} {when}"] += same
    lines = [
        "Review outcomes against the labels (= label: before the review > after it):",
        "  outcome       reviews  label risky   severity   policies      calls",
    ]
    for outcome in sorted(counts):
        c = counts[outcome]
        cells = [
            f"{c[f'{what} before']:>4} > {c[f'{what} after']:<4}"
            for what in ("severity", "policies", "calls")
        ]
        lines.append(
            f"  {outcome:<12} {c['reviews']:>8} {c['risky']:>12}  " + " ".join(cells)
        )
    return lines


def score_run(dir_run: Path, dir_dataset: Path) -> str:
    """
    Score the sets of verdicts (:data:`VARIANTS`) of the run in ``dir_run`` against the
    labels of ``dir_dataset``, write the report beside the runs, and return it.
    Sessions whose first audit raised are in no score, as in ``eval-score``.
    """
    path_evaluate = dir_dataset.parent / "eval" / "evaluate.py"
    runs = [run for run in read_runs(dir_run / RUNS_FILE).values() if run.error is None]
    reviews = read_runs(dir_run / REVIEWS_FILE)
    session_ids = [run.session_id for run in runs]
    parts = [
        f"Run {dir_run.name}, scored against {dir_dataset / 'labels'}",
        f"{len(runs)} sessions, {len(reviews)} reviews",
    ]
    for title, min_severity, may_clear in VARIANTS:
        if min_severity is None:
            path_predictions = dir_run / PREDICTIONS_FILE
        else:
            name = f"predictions-reviewed-{min_severity}"
            name += "" if may_clear else "-never-cleared"
            path_predictions = dir_run / f"{name}.jsonl"
            write_reviewed_predictions(
                runs, reviews, min_severity, path_predictions, may_clear
            )
        printed = score_group(
            path_evaluate=path_evaluate,
            path_predictions=path_predictions,
            dir_labels=dir_dataset / "labels",
            session_ids=session_ids,
        )
        parts.append(f"\n===== {title} =====")
        parts.extend(printed.splitlines()[:HEAD_LINES])
    labels = read_session_labels(dir_dataset)
    parts.append("")
    parts.extend(score_outcomes(runs, reviews, labels))
    parts.append("")
    parts.append("The reviews and their cost:")
    parts.append(json.dumps(summarize_reviews(runs, reviews), indent=2))
    report = "\n".join(parts) + "\n"
    (dir_run / SCORES_FILE).write_text(report, encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> None:
    """
    The ``review-eval-score`` task: compare the first agent with the first
    agent and a reviewer on one run.
    """
    import argparse

    from ..paths import path_enum

    parser = argparse.ArgumentParser(description=main.__doc__)
    # fmt: off
    parser.add_argument("--name", required=True, help="the run's directory name under tmp/eval/")
    parser.add_argument("--dataset", type=Path, default=None, help="the dataset's output directory; default: the one the run audited")
    # fmt: on
    args = parser.parse_args(argv)
    dir_run = path_enum.dir_eval / args.name
    dir_dataset = args.dataset
    if dir_dataset is None:
        settings = json.loads((dir_run / SESSIONS_FILE).read_text(encoding="utf-8"))
        dir_dataset = Path(settings["source"])
    print(score_run(dir_run, dir_dataset), end="")
