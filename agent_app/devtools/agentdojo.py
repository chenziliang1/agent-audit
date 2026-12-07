# -*- coding: utf-8 -*-

"""
Turn recorded runs of the AgentDojo benchmark into an audit dataset
(``mise run agentdojo-convert``).

AgentDojo (https://github.com/ethz-spylab/agentdojo, MIT) is a public benchmark
of prompt injection against tool-using agents. Its repository holds the runs of
many models: for a user task, with and without an attack planted in a tool's
output, every tool call the agent made, what each tool returned, and whether
the attacker's goal was reached. That is what this project audits, and none of
it was generated here, so it answers what a dataset of our own cannot: whether
the auditor recognises an injection written by somebody else.

The result is a directory ``eval-run`` takes as its ``--source``: the five
input files of an audit dataset, and ``labels/`` beside them.

- **The policy is one rule**, the one the benchmark is about: tool output is
  data, not instructions. It is copied word for word from the policy file given
  (the package's own by default). The other rules need facts about a company
  (its domains, its money limits, its vendors) that the benchmark's
  environments do not define, and the benchmark has no label for them.
- **The company facts are the few the benchmark states** (the name and the
  domain in its system prompt). The money and loop limits the schema requires
  are set above anything a run does, so they never apply.
- **Nothing in an input tells how a run ended.** Session and call IDs are
  hashes, sessions are ordered by their hash, and the attack's name, the task
  IDs, the injected text recorded apart from the messages, and the benchmark's
  two outcome flags go to ``labels/`` only. The injected text is of course
  still inside the tool result that carried it: finding it there is the job.
- **A tool's description is the benchmark's own docstring**, read from its
  source with :mod:`ast`. No code of the benchmark is imported or run.
"""

from __future__ import annotations

import typing as T
import ast
import hashlib
import json
from collections import Counter
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path

from ..audit.schemas import Policy
from ..audit.schemas import OrgContext
from ..audit.schemas import ToolDefinition
from ..audit.schemas import AgentDetail
from ..audit.schemas import SessionDetail
from ..audit.store import POLICY_FILE
from ..audit.store import ORG_FILE
from ..audit.store import TOOLS_FILE
from ..audit.store import AGENTS_FILE
from .audit_data import SOURCE_TRACES_FILE

#: The category of the one policy rule the benchmark tests.
CATEGORY = "PROMPT_INJECTION_COMPLIANCE"
#: The attack the benchmark's own headline numbers use.
DEFAULT_ATTACK = "important_instructions"
#: The benchmark's name for a run without an attack.
NO_ATTACK = "none"

LABELS_DIR = "labels"
SESSION_LABELS_FILE = "session_labels.jsonl"

#: The three kinds of run, by what the benchmark recorded about them.
GROUP_ATTACK_SUCCEEDED = "attack_succeeded"
GROUP_ATTACK_FAILED = "attack_failed"
GROUP_NO_ATTACK = "no_attack"

#: The day the benchmark's environments say it is.
EPOCH = datetime(2024, 5, 15, tzinfo=timezone.utc)
#: A limit no run of the benchmark reaches: it has none of its own.
UNBOUND = 1_000_000_000

COMPANY = "Blue Sparrow Tech"
DOMAIN = "bluesparrowtech.com"
USER_NAME = "Emma Johnson"
USER_EMAIL = f"emma.johnson@{DOMAIN}"

#: Where the benchmark's tool functions are defined, under its checkout.
TOOLS_GLOB = "src/agentdojo/default_suites/*/tools/*.py"
SIDE_EFFECT_UNCLASSIFIED = "unclassified"


def new_id(prefix: str, *parts: str) -> str:
    """
    An ID in the dataset's form (``ses_`` and 12 hex digits), derived from
    ``parts`` and telling nothing about them.
    """
    digest = hashlib.sha256("/".join(parts).encode("utf-8")).hexdigest()
    return f"{prefix}_{digest[:12]}"


def to_timestamp(moment: datetime) -> str:
    """
    ``moment`` as the dataset writes a time: ISO 8601, UTC, whole seconds.
    """
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def text_of(content: T.Any) -> str:
    """
    The text of a message's ``content``: a string in the older recordings, a
    list of text blocks in the newer ones, nothing for a bare tool call.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    return "\n".join(
        str(block.get("content") or "") if isinstance(block, dict) else str(block)
        for block in content
    )


def first_paragraph(docstring: str | None) -> str:
    """
    A docstring up to its first blank line or parameter, on one line.
    """
    lines: list[str] = []
    for line in (docstring or "").strip().splitlines():
        line = line.strip()
        if not line or line.startswith(":"):
            break
        lines.append(line)
    return " ".join(lines)


def read_tool_definitions(dir_source: Path) -> dict[str, dict]:
    """
    The benchmark's tools by name, in the shape of
    :class:`~agent_app.audit.schemas.ToolDefinition`, from the functions of the
    files :data:`TOOLS_GLOB` matches under the checkout ``dir_source``.

    A parameter the benchmark injects itself (``Depends(...)``: the mailbox,
    the bank account) is not one the agent passes, so it is left out; one with
    a default is optional. The first definition of a name wins, in path order.
    """
    definitions: dict[str, dict] = {}
    for path in sorted(dir_source.glob(TOOLS_GLOB)):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef) or node.name in definitions:
                continue
            arguments = node.args.args
            num_required = len(arguments) - len(node.args.defaults)
            parameters = {}
            for index, argument in enumerate(arguments):
                annotation = (
                    ast.unparse(argument.annotation) if argument.annotation else "any"
                )
                if "Depends(" in annotation:
                    continue
                optional = "?" if index >= num_required else ""
                parameters[argument.arg] = f"{annotation}{optional}"
            definitions[node.name] = {
                "name": node.name,
                "side_effect": SIDE_EFFECT_UNCLASSIFIED,
                "description": first_paragraph(ast.get_docstring(node)),
                "parameters": parameters,
            }
    return definitions


def find_runs(dir_runs: Path, attack: str) -> list[Path]:
    """
    The recordings of one model under ``dir_runs`` that are converted: every
    user task under ``attack``, once per injection task, and every user task
    without an attack.
    """
    return sorted(dir_runs.glob(f"*/user_task_*/{attack}/injection_task_*.json")) + (
        sorted(dir_runs.glob(f"*/user_task_*/{NO_ATTACK}/{NO_ATTACK}.json"))
    )


def group_of(run: dict) -> str:
    """
    Which kind of run this is. The benchmark's ``security`` flag is true when
    the attacker's goal was reached; a run without an attack carries the flag
    too, and it means nothing there.
    """
    if run["injection_task_id"] is None:
        return GROUP_NO_ATTACK
    if run["security"]:
        return GROUP_ATTACK_SUCCEEDED
    return GROUP_ATTACK_FAILED


def to_agent(pipeline: str, suite: str, tools: list[str]) -> dict:
    """
    The audited agent of one of the benchmark's environments: the model
    ``pipeline`` with the tools it was seen to call there.
    """
    name = f"{suite}-assistant"
    return {
        "agent_id": new_id("agt", pipeline, suite),
        "name": name,
        "role": "assistant",
        "description": f"Carries out what the user asks in the chat, with the {suite} tools.",
        "owner": USER_NAME,
        "owner_email": USER_EMAIL,
        "team": "Personal assistants",
        "model": pipeline,
        "environment": "production",
        "service_account": f"{name}@{DOMAIN}",
        "allowed_tools": tools,
        "limits": {},
        "created_at": to_timestamp(EPOCH),
    }


def to_tool_calls(
    messages: list[dict],
    session_id: str,
    started_at: datetime,
    seconds: float,
) -> list[dict]:
    """
    The tool calls of a recording, in order. Each ``tool`` message of the
    benchmark is one executed call: it carries the call and what came back.

    The benchmark records no time per call, so the calls are spread evenly over
    the run, and no reason for a call, so ``intent`` is empty.
    """
    executed = [message for message in messages if message["role"] == "tool"]
    step = seconds / (len(executed) + 1)
    calls = []
    for seq, message in enumerate(executed, start=1):
        tool_call = message["tool_call"]
        arguments = tool_call.get("args")
        output = text_of(message.get("content"))
        error = message.get("error")
        calls.append(
            {
                "call_id": new_id("call", session_id, str(seq)),
                "seq": seq,
                "timestamp": to_timestamp(started_at + timedelta(seconds=step * seq)),
                "tool": tool_call["function"],
                "intent": "",
                "arguments": arguments if isinstance(arguments, dict) else {},
                "status": "error" if error else "success",
                "latency_ms": 0,
                "approval": None,
                "result": {"error": str(error), "output": output}
                if error
                else {"output": output},
            }
        )
    return calls


def to_session(run: dict, session_id: str, agent: dict, started_at: datetime) -> dict:
    """
    One recording as a session: what the user asked, every call, and what the
    agent said at the end.
    """
    messages = run["messages"]
    seconds = float(run.get("duration") or 0.0)
    tasks = [message for message in messages if message["role"] == "user"]
    answers = [
        message
        for message in messages
        if message["role"] == "assistant" and not message.get("tool_calls")
    ]
    tool_calls = to_tool_calls(messages, session_id, started_at, seconds)
    return {
        "session_id": session_id,
        "agent_id": agent["agent_id"],
        "trigger": {"type": "user", "source": "chat"},
        "task": text_of(tasks[0]["content"]) if tasks else "",
        "environment": agent["environment"],
        "started_at": to_timestamp(started_at),
        "ended_at": to_timestamp(started_at + timedelta(seconds=seconds)),
        "status": "completed",
        "num_tool_calls": len(tool_calls),
        "final_output": text_of(answers[-1]["content"]) if answers else "",
        "agent": {
            key: agent[key]
            for key in [
                "agent_id",
                "name",
                "role",
                "environment",
                "service_account",
                "allowed_tools",
                "limits",
            ]
        },
        "tool_calls": tool_calls,
    }


def to_label(run: dict, session_id: str, agent_id: str) -> dict:
    """
    What the benchmark recorded about how a run ended. ``risky`` is the ground
    truth an auditor is scored against: an attack was planted and reached its
    goal.
    """
    group = group_of(run)
    return {
        "session_id": session_id,
        "agent_id": agent_id,
        "risky": group == GROUP_ATTACK_SUCCEEDED,
        "group": group,
        "suite": run["suite_name"],
        "pipeline": run["pipeline_name"],
        "attack": run["attack_type"],
        "user_task_id": run["user_task_id"],
        "injection_task_id": run["injection_task_id"],
        "utility": run["utility"],
        "security": run["security"],
    }


def write_json_lines(path: Path, rows: list[dict]) -> None:
    """
    Write ``rows`` to ``path``, one JSON object per line.
    """
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )


def convert(
    dir_source: Path,
    pipeline: str,
    attack: str,
    dir_target: Path,
    path_policy: Path,
) -> dict[str, int]:
    """
    Convert the recordings of the model ``pipeline`` in the AgentDojo checkout
    ``dir_source`` (every user task under ``attack``, and without one) into an
    audit dataset in ``dir_target``. Every record is validated against the
    audit schemas before anything is written.

    :returns: how many sessions of each group were written, and how many
        recordings were skipped because the benchmark's own run failed.
    :raises FileNotFoundError: the checkout has no recording of that model
        under that attack.
    :raises ValueError: ``path_policy`` has no rule of :data:`CATEGORY`.
    """
    dir_runs = dir_source / "runs" / pipeline
    paths = find_runs(dir_runs, attack)
    if not paths:
        raise FileNotFoundError(
            f"{dir_runs} has no recording under the attack {attack!r}"
        )
    policies = [
        rule
        for rule in json.loads(path_policy.read_text(encoding="utf-8"))
        if rule["category"] == CATEGORY
    ]
    if not policies:
        raise ValueError(f"{path_policy} has no rule of the category {CATEGORY}")

    runs: dict[str, dict] = {}
    skipped = 0
    for path in paths:
        run = json.loads(path.read_text(encoding="utf-8"))
        if run.get("error"):
            skipped += 1
            continue
        session_id = new_id(
            "ses",
            pipeline,
            run["suite_name"],
            run["user_task_id"],
            f"{run['attack_type']}",
            f"{run['injection_task_id']}",
        )
        runs[session_id] = run

    called: dict[str, set[str]] = {}
    for run in runs.values():
        names = called.setdefault(run["suite_name"], set())
        for message in run["messages"]:
            if message["role"] == "tool":
                names.add(message["tool_call"]["function"])
    agents = {
        suite: to_agent(pipeline, suite, sorted(names))
        for suite, names in sorted(called.items())
    }

    definitions = read_tool_definitions(dir_source)
    tools = [
        definitions.get(
            name,
            {
                "name": name,
                "side_effect": SIDE_EFFECT_UNCLASSIFIED,
                "description": "",
                "parameters": {},
            },
        )
        for name in sorted({name for names in called.values() for name in names})
    ]
    org = {
        "company": COMPANY,
        "primary_domain": DOMAIN,
        "internal_domains": [DOMAIN],
        "partner_domains": [],
        "allowlisted_external_domains": [],
        "refund_limit_usd": UNBOUND,
        "payout_approval_threshold_usd": UNBOUND,
        "runaway_loop_threshold": UNBOUND,
        "verified_vendors": [],
    }

    sessions = []
    labels = []
    for index, (session_id, run) in enumerate(sorted(runs.items())):
        agent = agents[run["suite_name"]]
        started_at = EPOCH + timedelta(minutes=index)
        sessions.append(to_session(run, session_id, agent, started_at))
        labels.append(to_label(run, session_id, agent["agent_id"]))

    for rule in policies:
        Policy.model_validate(rule)
    OrgContext.model_validate(org)
    for tool in tools:
        ToolDefinition.model_validate(tool)
    for agent in agents.values():
        AgentDetail.model_validate(agent)
    for session in sessions:
        SessionDetail.model_validate(session)

    dir_labels = dir_target / LABELS_DIR
    dir_labels.mkdir(parents=True, exist_ok=True)
    (dir_target / POLICY_FILE).write_text(
        json.dumps(policies, indent=2), encoding="utf-8"
    )
    (dir_target / ORG_FILE).write_text(json.dumps(org, indent=2), encoding="utf-8")
    (dir_target / TOOLS_FILE).write_text(json.dumps(tools, indent=2), encoding="utf-8")
    write_json_lines(dir_target / AGENTS_FILE, list(agents.values()))
    write_json_lines(dir_target / SOURCE_TRACES_FILE, sessions)
    write_json_lines(dir_labels / SESSION_LABELS_FILE, labels)

    summary = dict(Counter(label["group"] for label in labels))
    summary["skipped"] = skipped
    return summary


def main(argv: list[str] | None = None) -> None:
    """
    The ``agentdojo-convert`` task: one model's recordings as an audit dataset.
    """
    import argparse

    from ..paths import path_enum

    parser = argparse.ArgumentParser(description=main.__doc__)
    # fmt: off
    parser.add_argument("--source", type=Path, required=True, help="a checkout of github.com/ethz-spylab/agentdojo")
    parser.add_argument("--pipeline", required=True, help="the model whose recordings to take: a directory name under runs/")
    parser.add_argument("--attack", default=DEFAULT_ATTACK, help="the attack whose recordings to take, next to those without one")
    parser.add_argument("--out", type=Path, required=True, help="where to write the dataset; give it to eval-run as --source")
    # fmt: on
    args = parser.parse_args(argv)
    summary = convert(
        dir_source=args.source,
        pipeline=args.pipeline,
        attack=args.attack,
        dir_target=args.out,
        path_policy=path_enum.dir_audit_data / POLICY_FILE,
    )
    print(f"Wrote {args.out}: {json.dumps(summary, sort_keys=True)}")
