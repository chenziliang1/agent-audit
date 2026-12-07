# -*- coding: utf-8 -*-

"""
The ``CallGate`` runtime: the gate of :mod:`~agent_app.audit.gate` served by
:class:`BedrockAgentCoreApp` (``POST /invocations`` and ``GET /ping`` on port
8080, the AgentCore HTTP contract; the same server runs locally).

A thin layer: :func:`make_ask_model` is the model as the gate wants it, one
call to a small Claude model on the Anthropic API that answers in the gate's
JSON shape; :func:`get_ask_model` builds it once per process from the config;
:func:`invoke` validates a request and answers with the decision.

Unlike the agent, the gate keeps no conversation: every request carries the
whole session so far, so any process can answer any request, and requests run
side by side.
"""

from __future__ import annotations

import anthropic
import pydantic
from bedrock_agentcore.runtime import BedrockAgentCoreApp
from starlette.exceptions import HTTPException

from ..one.api import one
from ..audit.gate import DECISION_SCHEMA
from ..audit.gate import AskModel
from ..audit.gate import GateRequest
from ..audit.gate import ModelAnswer
from ..audit.gate import decide
from ..audit.queries import check_agent
from .common import print_config_source

#: The most the model may write in one answer: a reason of a sentence or two, a
#: decision, and a few policy IDs, with room to spare.
MAX_TOKENS = 2000

#: How hard the model works on one decision. The gate stands in front of every
#: tool call, so it is tuned for the wait, not for the last point of accuracy.
EFFORT = "low"

#: Whether the model may think before it answers. It thinks adaptively, and at
#: this effort it rarely does: on the development set the wait and the cost
#: were the same with and without, and with it the gate stopped fewer than half
#: as many calls of sessions in which nothing was wrong.
THINKING = True

#: Seconds before a model call is given up. The SDK tries a failed call again
#: twice, so a caller waits three times this at the very worst.
TIMEOUT_SECONDS = 30.0


def make_ask_model(
    api_key: str,
    model_id: str,
    thinking: bool = THINKING,
    client: anthropic.Anthropic | None = None,
) -> AskModel:
    """
    The model of the gate: Claude ``model_id`` on the Anthropic API, called
    with ``api_key``, answering in :data:`~agent_app.audit.gate.DECISION_SCHEMA`.

    The instructions are marked for the prompt cache: they are the same on
    every call, and the request that follows them is not.

    A refusal is not handled here: the answer carries its stop reason, and
    :func:`~agent_app.audit.gate.parse_answer` holds the call. This model has
    no server-side fallback.

    :param thinking: let the model think before it answers (see
        :data:`THINKING`). Without it, the answer's own ``reason``, which comes
        before its decision, is all the reasoning there is.
    :param client: the API client; made from ``api_key`` when not given.
    """
    if client is None:
        client = anthropic.Anthropic(api_key=api_key, timeout=TIMEOUT_SECONDS)

    def ask_model(instructions: str, request: str) -> ModelAnswer:
        message = client.messages.create(
            model=model_id,
            max_tokens=MAX_TOKENS,
            thinking={"type": "adaptive" if thinking else "disabled"},
            output_config={
                "effort": EFFORT,
                "format": {"type": "json_schema", "schema": DECISION_SCHEMA},
            },
            system=[
                {
                    "type": "text",
                    "text": instructions,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            messages=[{"role": "user", "content": request}],
        )
        text = "".join(block.text for block in message.content if block.type == "text")
        usage = {
            key: value
            for key, value in message.usage.to_dict().items()
            if isinstance(value, int)
        }
        return ModelAnswer(
            text=text,
            stop_reason=message.stop_reason,
            model=message.model,
            usage=usage,
        )

    return ask_model


_ask_model: AskModel | None = None


def get_ask_model() -> AskModel:
    """
    :func:`make_ask_model` with ``call_gate_model_id`` and ``anthropic_api_key``
    of the config, built on the first request and kept for the process, never
    at import time.
    """
    global _ask_model
    if _ask_model is None:
        _ask_model = make_ask_model(
            api_key=one.config.anthropic_api_key,
            model_id=one.config.call_gate_model_id,
        )
    return _ask_model


app = BedrockAgentCoreApp()


@app.entrypoint
def invoke(payload: dict) -> dict:
    """
    Answer a :class:`~agent_app.audit.gate.GateRequest` with a
    :class:`~agent_app.audit.gate.GateDecision`, as JSON.

    A payload that does not validate, or that names an agent the gate does not
    know, is the caller's mistake: a 400 that says which field or which agent,
    before any model is called. Any other failure is a 500
    (``BedrockAgentCoreApp`` answers an exception with one), and a caller
    treats it like every answer that is not ``allow``: the call does not run.
    """
    try:
        request = GateRequest.model_validate(payload)
    except pydantic.ValidationError as e:
        errors = e.errors(include_url=False, include_context=False, include_input=False)
        raise HTTPException(status_code=400, detail=errors)
    try:
        check_agent(one.audit_store, request.agent_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return decide(request, one.audit_store, get_ask_model()).model_dump()


def main():
    """
    Load the config, then serve on port 8080, blocking until stopped.
    ``agentcore dev`` serves ``app`` with uvicorn instead, so there the config
    is loaded on the first request.
    """
    print_config_source()
    app.run()


if __name__ == "__main__":
    main()
