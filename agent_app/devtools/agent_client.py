# -*- coding: utf-8 -*-

"""
A small client to call an agent runtime's HTTP server by hand, the way
AgentCore Runtime calls it: ``POST /invocations`` with a JSON payload, and the
runtime session ID in a header. ``mise run ac-local-<slug>-call`` uses it on a
local agent server, started with ``ac-local-<slug>`` or ``ac-dev-<slug>``.
"""

from __future__ import annotations

import typing as T
import os
import json
import argparse

import httpx

AGENT_URL_VAR = "AGENT_URL"
"""
The base URL of the agent server to call when ``--url`` is not given, such as
``AGENT_URL=http://localhost:18732``.
"""

SESSION_ID_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"
"""
The header that carries the runtime session ID; AgentCore Runtime sets it from
``runtimeSessionId`` of ``InvokeAgentRuntime``.
"""


def invoke_agent(
    url: str,
    payload: dict,
    session_id: str | None = None,
    timeout: float = 300,
) -> dict:
    """
    Send ``payload`` to the agent server at the base URL ``url``, and return
    its JSON answer.

    :param session_id: the runtime session ID to send, if any.
    :param timeout: seconds to wait: an answer can take several model calls.

    :raises httpx.HTTPStatusError: the server answered with an error status.
    """
    headers = {}
    if session_id:
        headers[SESSION_ID_HEADER] = session_id
    response = httpx.post(
        f"{url.rstrip('/')}/invocations",
        json=payload,
        headers=headers,
        timeout=timeout,
    )
    response.raise_for_status()
    return response.json()


def stream_agent(
    url: str,
    payload: dict,
    session_id: str | None = None,
    timeout: float = 300,
) -> T.Iterator[dict]:
    """
    Send ``payload`` with ``stream`` on to the agent server at the base URL
    ``url``, and give each event of its answer as it arrives: the server-sent
    events of an agent that tells its steps while it works. The last event
    carries the answer; an event with an ``error`` field is how the server
    reports a failure after its first event.

    :raises httpx.HTTPStatusError: the server answered with an error status.
    """
    headers = {}
    if session_id:
        headers[SESSION_ID_HEADER] = session_id
    with httpx.stream(
        "POST",
        f"{url.rstrip('/')}/invocations",
        json={**payload, "stream": True},
        headers=headers,
        timeout=timeout,
    ) as response:
        if response.is_error:
            response.read()
            response.raise_for_status()
        for line in response.iter_lines():
            if line.startswith("data:"):
                yield json.loads(line[len("data:") :])


def print_answer(answer: T.Any) -> None:
    """
    Print an agent's answer: its ``result`` text, then every other field as
    JSON; an answer without a ``result`` text as JSON.
    """
    result = answer.get("result") if isinstance(answer, dict) else None
    if isinstance(result, str):
        print(result)
        rest = {key: value for key, value in answer.items() if key != "result"}
        if rest:
            print(json.dumps(rest, indent=2))
    else:
        print(json.dumps(answer, indent=2))


def main(args: list[str] | None = None) -> int:
    """
    ``agent_client --prompt <text> [--url <url>] [--session-id <id>]``: print
    the agent's answer: its text, then every other field of the response as
    JSON (the structured part a caller reads instead of the text). Exit 1 if
    the server answers with an error.

    ``--payload <json>`` instead of ``--prompt`` sends that JSON object as it
    is, for a runtime whose request is not a prompt; an answer without a
    ``result`` text is printed as JSON.

    ``--stream`` asks the agent to tell its steps while it works, and prints
    each event as it arrives: a line per step, then the answer.
    """
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    url = os.environ.get(AGENT_URL_VAR)
    parser.add_argument(
        "--url",
        default=url,
        required=url is None,
        help=f"the base URL (default: ${AGENT_URL_VAR})",
    )
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--prompt", help="what to ask the agent")
    what.add_argument("--payload", help="the whole request, as a JSON object")
    parser.add_argument(
        "--session-id",
        default=None,
        help="a runtime session ID, to continue a conversation",
    )
    parser.add_argument(
        "--stream",
        action="store_true",
        help="print the agent's steps as they happen, then its answer",
    )
    parsed = parser.parse_args(args)
    print(f"Agent server: {parsed.url}")
    if parsed.payload is None:
        print(f"prompt: {parsed.prompt}")
        payload = {"prompt": parsed.prompt}
    else:
        print(f"payload: {parsed.payload}")
        payload = json.loads(parsed.payload)
    try:
        if parsed.stream:
            for event in stream_agent(parsed.url, payload, parsed.session_id):
                if "error" in event:
                    print(f"error: {event['error']}")
                    return 1
                if event.get("type") == "step":
                    step = event["step"]
                    print(f"step: {step['tool']} {step.get('target') or ''}".rstrip())
                else:
                    print_answer(event.get("answer", event))
            return 0
        answer = invoke_agent(
            parsed.url,
            payload,
            session_id=parsed.session_id,
        )
    except httpx.HTTPStatusError as e:
        print(f"error: {e}")
        return 1
    print_answer(answer)
    return 0
