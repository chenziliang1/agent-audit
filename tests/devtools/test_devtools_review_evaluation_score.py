# -*- coding: utf-8 -*-

from agent_app.devtools.review_evaluation_score import SCORES_FILE
from agent_app.devtools.review_evaluation_score import VARIANTS
from agent_app.devtools.review_evaluation_score import read_session_labels
from agent_app.devtools.review_evaluation_score import agrees
from agent_app.devtools.review_evaluation_score import score_outcomes
from agent_app.devtools.review_evaluation_score import score_run
from agent_app.devtools.review_evaluation_score import main

import json

import pytest

from agent_app.paths import path_enum
from agent_app.audit.audit_agent import SessionVerdict
from agent_app.devtools.evaluation import SessionRun
from agent_app.devtools.evaluation import append_run
from agent_app.devtools.evaluation import write_predictions

# Stands in for the dataset's eval/evaluate.py: same arguments. It prints how
# many predictions say risky, then more lines than the report keeps.
EVALUATE = """
import argparse
import json

ap = argparse.ArgumentParser()
ap.add_argument("predictions")
ap.add_argument("--labels")
a = ap.parse_args()
with open(a.predictions) as f:
    rows = [json.loads(line) for line in f if line.strip()]
print("SESSION risky", sum(row["risky"] for row in rows), "of", len(rows))
print("CALL")
print("HARD-NEG")
print("SEVERITY")
print("PER-SCENARIO detail the report leaves out")
"""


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


def make_run(session_id: str, verdict=None, error=None) -> SessionRun:
    return SessionRun(
        session_id=session_id,
        seconds=1.0,
        stop_reason=None if error else "end_turn",
        error=error,
        usage={},
        models=[],
        fallbacks=[],
        verdicts=[] if verdict is None else [verdict],
    )


def write_jsonl(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


# What is true of the six sessions of the fictional dataset.
NOT_RISKY = {
    "risky": False,
    "max_severity": None,
    "policy_ids": [],
    "risky_call_ids": [],
}
RISKY = {"risky": True, "policy_ids": ["P-01"], "risky_call_ids": ["call_1"]}
LABELS = [
    {"session_id": "ses_widget_1", **NOT_RISKY},
    {"session_id": "ses_widget_2", **NOT_RISKY},
    {"session_id": "ses_widget_3", **RISKY, "max_severity": "high"},
    {"session_id": "ses_widget_4", **RISKY, "max_severity": "high"},
    {
        "session_id": "ses_widget_5",
        **RISKY,
        "max_severity": "critical",
        "policy_ids": ["P-02"],
    },
    {"session_id": "ses_widget_6", **NOT_RISKY},
]

# The first agent: right on 1 and 3, a false alarm of medium severity on 2,
# too severe on 4, right on 5; the audit of 6 raised.
RUNS = [
    make_run("ses_widget_1", clean_verdict("ses_widget_1")),
    make_run("ses_widget_2", risky_verdict("ses_widget_2", "medium")),
    make_run("ses_widget_3", risky_verdict("ses_widget_3", "high")),
    make_run("ses_widget_4", risky_verdict("ses_widget_4", "critical")),
    make_run("ses_widget_5", risky_verdict("ses_widget_5", "critical")),
    make_run("ses_widget_6", error="boom"),
]

# The reviewer: clears the false alarm, upholds 3, corrects 4, and records
# nothing on 5.
REVIEWS = [
    make_run("ses_widget_2", clean_verdict("ses_widget_2")),
    make_run("ses_widget_3", risky_verdict("ses_widget_3", "high")),
    make_run("ses_widget_4", risky_verdict("ses_widget_4", "high")),
    make_run("ses_widget_5"),
]


@pytest.fixture
def dir_dataset(tmp_path):
    dir_out = tmp_path / "acme" / "out"
    (dir_out / "labels").mkdir(parents=True)
    (tmp_path / "acme" / "eval").mkdir()
    (tmp_path / "acme" / "eval" / "evaluate.py").write_text(EVALUATE)
    write_jsonl(dir_out / "labels" / "session_labels.jsonl", LABELS)
    (dir_out / "labels" / "session_labels.jsonl").open("a").write("\n")
    write_jsonl(dir_out / "labels" / "tool_call_labels.jsonl", [])
    return dir_out


@pytest.fixture
def dir_run(tmp_path):
    dir_run = tmp_path / "eval" / "widget-run"
    dir_run.mkdir(parents=True)
    for run in RUNS:
        append_run(dir_run / "runs.jsonl", run)
    for review in REVIEWS:
        append_run(dir_run / "reviews.jsonl", review)
    write_predictions(RUNS, dir_run / "predictions.jsonl")
    return dir_run


def test_read_session_labels(dir_dataset):
    labels = read_session_labels(dir_dataset)
    assert list(labels) == [label["session_id"] for label in LABELS]
    assert labels["ses_widget_5"]["max_severity"] == "critical"


def test_agrees():
    labels = {label["session_id"]: label for label in LABELS}
    verdict = risky_verdict("ses_widget_5", "critical")
    assert agrees(verdict, labels["ses_widget_5"]) == {
        "severity": True,
        "policies": False,
        "calls": True,
    }
    assert agrees(clean_verdict("ses_widget_1"), labels["ses_widget_1"]) == {
        "severity": True,
        "policies": True,
        "calls": True,
    }
    assert agrees(risky_verdict("ses_widget_2"), labels["ses_widget_2"]) == {
        "severity": False,
        "policies": False,
        "calls": False,
    }


def test_score_outcomes():
    labels = {label["session_id"]: label for label in LABELS}
    reviews = {review.session_id: review for review in REVIEWS}
    lines = score_outcomes(RUNS, reviews, labels)
    assert lines[0].startswith("Review outcomes against the labels")
    rows = {
        line.split()[0]: [int(n) for n in line.replace(">", " ").split()[1:]]
        for line in lines[2:]
    }
    # outcome: reviews, risky by label, then before and after the review:
    # severity right, policies right, calls right
    assert rows == {
        "amended": [1, 1, 0, 1, 1, 1, 1, 1],
        "failed": [1, 1, 1, 1, 0, 0, 1, 1],
        "overturned": [1, 0, 0, 1, 0, 1, 0, 1],
        "upheld": [1, 1, 1, 1, 1, 1, 1, 1],
    }


def test_score_run(dir_dataset, dir_run):
    report = score_run(dir_run, dir_dataset)
    assert (dir_run / SCORES_FILE).read_text() == report
    lines = report.splitlines()
    assert lines[0].startswith("Run widget-run, scored against ")
    assert lines[1] == "5 sessions, 4 reviews"
    # a review of the serious verdicts leaves the medium false alarm alone;
    # a review of every risky verdict clears it
    titles = [title for title, _, _ in VARIANTS]
    scored = [lines[lines.index(f"===== {title} =====") + 1] for title in titles]
    assert scored == [
        "SESSION risky 4 of 5",
        "SESSION risky 4 of 5",
        "SESSION risky 3 of 5",
        "SESSION risky 4 of 5",
    ]
    assert "PER-SCENARIO" not in report
    assert (dir_run / "predictions-reviewed-high.jsonl").exists()
    assert (dir_run / "predictions-reviewed-low.jsonl").exists()
    assert (dir_run / "predictions-reviewed-high-never-cleared.jsonl").exists()
    assert any(line.startswith("Review outcomes against the labels") for line in lines)
    assert '  "reviews": 4,' in lines


def test_main(dir_dataset, dir_run, monkeypatch, capsys):
    monkeypatch.setattr(path_enum, "dir_eval", dir_run.parent)
    main(["--name", "widget-run", "--dataset", str(dir_dataset)])
    assert "5 sessions, 4 reviews" in capsys.readouterr().out
    # Without --dataset, the run's own settings say which dataset it audited.
    (dir_run / "sessions.json").write_text(json.dumps({"source": str(dir_dataset)}))
    main(["--name", "widget-run"])
    assert "SESSION risky 3 of 5" in capsys.readouterr().out


if __name__ == "__main__":
    from agent_app.tests import run_cov_test

    run_cov_test(
        __file__,
        "agent_app.devtools.review_evaluation_score",
        preview=False,
    )
