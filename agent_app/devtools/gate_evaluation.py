# -*- coding: utf-8 -*-

"""
Replay a dataset's sessions through the call gate: for every recorded tool
call, ask the gate what it would have decided just before that call ran.

The gate is given what an agent's harness would have at that moment: the task,
the calls made before it with their results, and the call itself without its
status and its result. Each call is replayed against the recorded session, so
a call is judged as if every earlier call had run, including the ones the gate
would have stopped.

Like :mod:`~agent_app.devtools.evaluation`, this module never opens the
dataset's ``labels/``: :mod:`~agent_app.devtools.gate_evaluation_score` is the
only code of the gate's evaluation that does.
"""

from __future__ import annotations

import typing as T
import json
import math
import time
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pydantic import BaseModel
from pydantic import Field

from ..audit.gate import AskModel
from ..audit.gate import PastCall
from ..audit.gate import GateRequest
from ..audit.gate import ModelAnswer
from ..audit.gate import ProposedCall
from ..audit.gate import decide
from ..audit.schemas import SessionDetail
from ..audit.store import AuditStore

#: US dollars per million tokens, by the usage key the Anthropic API reports.
#: Claude Haiku 5.5; a cache write costs 1.25 times the input price and a cache
#: read a tenth of it. An estimate, good for a budget cap.
USD_PER_MTOK = {
    "input_tokens": 0.10,
    "output_tokens": 0.50,
    "cache_creation_input_tokens": 0.125,
    "cache_read_input_tokens": 0.01,
}

RUNS_FILE = "gate_runs.jsonl"
SETTINGS_FILE = "gate_settings.json"


class CallRun(BaseModel):
    """
    What the gate decided on one recorded call, and what deciding took.
    """

    # fmt: off
    call_id: str = Field()
    session_id: str = Field()
    seq: int = Field()
    seconds: float = Field()
    decision: str | None = Field(default=None)  # None when the gate raised
    policy_ids: list[str] = Field(default_factory=list)
    reason: str = Field(default="")
    decided_by: str | None = Field(default=None)
    model: str | None = Field(default=None)
    stop_reason: str | None = Field(default=None)  # of the model call, when there was one
    usage: dict[str, int] = Field(default_factory=dict)
    error: str | None = Field(default=None)
    # fmt: on

    @property
    def cost_usd(self) -> float:
        """
        What the decision cost, estimated with :data:`USD_PER_MTOK`.
        """
        return sum(
            self.usage.get(key, 0) * price / 1_000_000
            for key, price in USD_PER_MTOK.items()
        )


def to_request(session: SessionDetail, index: int) -> GateRequest:
    """
    The gate's request for the call at ``index`` of ``session`` (from 0): the
    calls before it as they were recorded, and the call itself with its
    arguments, its intent, and its approval, but without what only running it
    gives (status, result, latency).
    """
    call = session.tool_calls[index]
    return GateRequest(
        agent_id=session.agent_id,
        task=session.task,
        trigger=session.trigger,
        history=[
            PastCall(
                tool=past.tool,
                arguments=past.arguments,
                status=past.status,
                result=past.result,
                intent=past.intent,
                approval=past.approval,
            )
            for past in session.tool_calls[:index]
        ],
        call=ProposedCall(
            tool=call.tool,
            arguments=call.arguments,
            intent=call.intent,
            approval=call.approval,
        ),
    )


def gate_call(
    session: SessionDetail,
    index: int,
    store: AuditStore,
    ask_model: AskModel,
    clock: T.Callable[[], float] = time.monotonic,
) -> CallRun:
    """
    Ask the gate about the call at ``index`` of ``session``. A gate that
    raises is recorded as an error, not as a decision.
    """
    call = session.tool_calls[index]
    answers: list[ModelAnswer] = []
    started = clock()
    try:
        decision = decide(
            to_request(session, index), store, ask_model, on_answer=answers.append
        )
    except Exception as e:  # noqa: BLE001
        return CallRun(
            call_id=call.call_id,
            session_id=session.session_id,
            seq=call.seq,
            seconds=round(clock() - started, 3),
            error=f"{type(e).__name__}: {e}"[:500],
        )
    seconds = round(clock() - started, 3)
    answer = answers[0] if answers else None
    return CallRun(
        call_id=call.call_id,
        session_id=session.session_id,
        seq=call.seq,
        seconds=seconds,
        decision=decision.decision,
        policy_ids=decision.policy_ids,
        reason=decision.reason,
        decided_by=decision.decided_by,
        model=decision.model,
        stop_reason=answer.stop_reason if answer else None,
        usage=answer.usage if answer else {},
    )


def read_runs(path: Path) -> dict[str, CallRun]:
    """
    The runs recorded in ``path``, by call; the last line of a call wins, which
    is how a call that failed and was run again is replaced.
    """
    runs: dict[str, CallRun] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                run = CallRun.model_validate_json(line)
                runs[run.call_id] = run
    return runs


def append_run(path: Path, run: CallRun) -> None:
    """
    Add ``run`` to ``path`` as one line.
    """
    with open(path, "a", encoding="utf-8") as f:
        f.write(run.model_dump_json() + "\n")


def run_gate_evaluation(
    sessions: list[SessionDetail],
    gate: T.Callable[[SessionDetail, int], CallRun],
    path_runs: Path,
    workers: int,
    max_cost_usd: float,
    report: T.Callable[[str], None] = print,
) -> list[CallRun]:
    """
    Ask the gate about every call of ``sessions`` that ``path_runs`` does not
    already hold without an error, ``workers`` at a time, appending each run as
    it finishes. The calls are independent of each other, so their order does
    not matter.

    Stops starting calls once the runs in ``path_runs`` are estimated to have
    cost ``max_cost_usd``.

    :returns: the runs of the calls of ``sessions`` that exist now, in order.
    """
    runs = read_runs(path_runs)
    calls = [
        (session, index)
        for session in sessions
        for index in range(len(session.tool_calls))
    ]
    todo = [
        (session, index)
        for session, index in calls
        if session.tool_calls[index].call_id not in runs
        or runs[session.tool_calls[index].call_id].error is not None
    ]
    lock = threading.Lock()
    state = {"spent": sum(run.cost_usd for run in runs.values()), "done": 0}
    report(f"{len(calls) - len(todo)} calls already decided, {len(todo)} to go")

    def work(item: tuple[SessionDetail, int]) -> None:
        with lock:
            if state["spent"] >= max_cost_usd:
                return
        run = gate(*item)
        with lock:
            append_run(path_runs, run)
            runs[run.call_id] = run
            state["spent"] += run.cost_usd
            state["done"] += 1
            if state["done"] % 200 == 0 or state["done"] == len(todo):
                report(
                    f"{state['done']}/{len(todo)} decided, "
                    f"about ${state['spent']:.2f} spent in this run directory"
                )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(work, todo))
    if state["spent"] >= max_cost_usd and state["done"] < len(todo):
        report(
            f"Stopped at the cost cap of ${max_cost_usd:.2f}: "
            f"{len(todo) - state['done']} calls were not decided"
        )
    return [
        runs[session.tool_calls[index].call_id]
        for session, index in calls
        if session.tool_calls[index].call_id in runs
    ]


def percentile(values: list[float], fraction: float) -> float:
    """
    The value below which ``fraction`` of ``values`` lie (nearest rank); 0.0
    for no values.
    """
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, math.ceil(fraction * len(ordered)))
    return ordered[rank - 1]


def summarize(runs: list[CallRun]) -> dict:
    """
    What a report of the run needs next to its scores: who decided how often,
    what the model's decisions cost, and how long a caller waited for one.
    """
    by_model = [run for run in runs if run.decided_by != "rule" and run.error is None]
    waits = [run.seconds for run in by_model]
    return {
        "calls": len(runs),
        "errors": sum(run.error is not None for run in runs),
        "decided_by": dict(Counter(run.decided_by for run in runs if run.decided_by)),
        "decisions": dict(Counter(run.decision for run in runs if run.decision)),
        "model_stop_reasons": dict(
            Counter(run.stop_reason for run in runs if run.stop_reason)
        ),
        "models": dict(Counter(run.model for run in runs if run.model)),
        "tokens": dict(
            sum((Counter(run.usage) for run in runs), Counter()),
        ),
        "cost_usd_estimate": round(sum(run.cost_usd for run in runs), 4),
        "model_seconds_p50": percentile(waits, 0.50),
        "model_seconds_p95": percentile(waits, 0.95),
        "model_seconds_max": max(waits, default=0.0),
    }


def main(argv: list[str] | None = None) -> None:  # pragma: no cover
    """
    The ``gate-eval-run`` task. Not covered by unit tests: it calls the model.
    Everything it calls is.
    """
    import argparse

    from ..paths import path_enum
    from ..one.api import one
    from ..runtimes.call_gate import make_ask_model
    from .audit_data import sync_audit_data
    from .evaluation import pick_sessions

    parser = argparse.ArgumentParser(description=main.__doc__)
    # fmt: off
    parser.add_argument("--source", type=Path, required=True, help="the dataset's output directory; its labels/ is never opened")
    parser.add_argument("--name", required=True, help="the run's directory name under tmp/eval/; an existing run is continued")
    parser.add_argument("--max-cost", type=float, required=True, help="stop starting calls at this estimated cost in US dollars")
    parser.add_argument("--sample", type=int, default=None, help="replay this many sessions drawn at random; default: all")
    parser.add_argument("--seed", type=int, default=0, help="the seed of the draw")
    parser.add_argument("--no-thinking", action="store_true", help="do not let the model think before it answers")
    parser.add_argument("--workers", type=int, default=8, help="model calls at a time")
    # fmt: on
    args = parser.parse_args(argv)

    dir_run = path_enum.dir_eval / args.name
    store = sync_audit_data(args.source, dir_run / "data")
    session_ids = pick_sessions(list(store.sessions), args.sample, args.seed)
    model_id = one.config.call_gate_model_id
    settings = {
        "source": str(args.source.resolve()),
        "sample": args.sample,
        "seed": args.seed,
        "model_id": model_id,
        "thinking": not args.no_thinking,
        "session_ids": session_ids,
    }
    (dir_run / SETTINGS_FILE).write_text(
        json.dumps(settings, indent=2), encoding="utf-8"
    )
    sessions = [store.sessions[session_id] for session_id in session_ids]
    print(
        f"Run {dir_run}: {len(sessions)} of {len(store.sessions)} sessions, "
        f"{sum(len(s.tool_calls) for s in sessions)} calls, model {model_id}"
    )
    ask_model = make_ask_model(
        api_key=one.config.anthropic_api_key,
        model_id=model_id,
        thinking=not args.no_thinking,
    )
    runs = run_gate_evaluation(
        sessions=sessions,
        gate=lambda session, index: gate_call(session, index, store, ask_model),
        path_runs=dir_run / RUNS_FILE,
        workers=args.workers,
        max_cost_usd=args.max_cost,
    )
    print(json.dumps(summarize(runs), indent=2))
