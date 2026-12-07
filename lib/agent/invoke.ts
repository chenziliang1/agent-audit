import { BedrockAgentCoreClient, InvokeAgentRuntimeCommand } from "@aws-sdk/client-bedrock-agentcore"
import { awsCredentialsProvider } from "@vercel/oidc-aws-credentials-provider"

import {
  type AgentStep,
  type AuditAgentResponse,
  AgentResponseError,
  parseAgentEvent,
  parseAgentResponse,
  splitSseEvents,
} from "./contract"

/**
 * Calling the `AuditAgent` runtime. SERVER ONLY: it reads the environment and
 * signs requests with AWS credentials.
 *
 * Two ways to reach the agent, chosen by the environment:
 *
 *   AGENTCORE_RUNTIME_AUDITAGENT_ARN   the deployed runtime, through
 *                                      `InvokeAgentRuntime`. The variable has the
 *                                      name `bind()` gives a runtime's ARN on the
 *                                      Python side.
 *   AGENT_URL                          a runtime on this machine (`mise run
 *                                      ac-local-audit-agent`, port 18734), over
 *                                      plain HTTP. No AWS involved. The same
 *                                      variable `agent_app/devtools/agent_client.py`
 *                                      reads.
 *
 * `AGENT_URL` wins when both are set: it is only ever set by someone who is
 * running the agent locally and wants the page to use it.
 *
 * The call to the deployed runtime is signed with AWS credentials, found in one
 * of two ways:
 *
 *   AWS_ROLE_ARN set     on Vercel. The function has no AWS key: it shows AWS the
 *                        OIDC token Vercel gives every invocation, and gets
 *                        temporary credentials of this role in exchange. The role
 *                        is the one of the `web_invoker` CDK stack, which can
 *                        invoke the runtime and do nothing else.
 *   AWS_ROLE_ARN unset   on a developer machine: the AWS SDK's default chain
 *                        (`AWS_PROFILE`, else the profile named "default").
 */

/** The header AgentCore Runtime sets from `runtimeSessionId`; a local server reads it the same way. */
const SESSION_ID_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"

/** Neither variable is set: the deployment is missing its configuration. */
export class AgentNotConfiguredError extends Error {}

/** One client per region for the life of the server process: it caches credentials. */
const clients = new Map<string, BedrockAgentCoreClient>()

/** The content type of an answer that is a stream of events. */
const EVENT_STREAM = "text/event-stream"

/** What either way of calling the agent gives back: the body, and whether it is a stream of events. */
interface AgentReply {
  isEventStream: boolean
  /** The body in pieces, as they arrive. */
  chunks: AsyncIterable<Uint8Array>
}

/**
 * Ask the agent `prompt` in the conversation `runtimeSessionId`, and return its
 * validated answer. An audit takes several model calls, so this takes from a
 * few seconds to a minute.
 *
 * The agent is asked to say what it is doing while it works: `onStep` is called
 * with every tool call it starts, as the call starts. A runtime deployed before
 * it could do that ignores the request and answers once, with JSON; `onStep`
 * is then never called, and the answer is the same.
 *
 * @throws AgentNotConfiguredError when no way to reach the agent is configured.
 * @throws AgentResponseError when the agent's answer has the wrong shape.
 * @throws AgentStreamError when the agent failed after its stream began.
 * @throws whatever the AWS SDK or `fetch` throws when the call itself fails.
 */
export async function invokeAuditAgent(
  prompt: string,
  runtimeSessionId: string,
  onStep?: (step: AgentStep) => void,
): Promise<AuditAgentResponse> {
  const payload = JSON.stringify({ prompt, stream: true })
  const localUrl = process.env.AGENT_URL
  const arn = process.env.AGENTCORE_RUNTIME_AUDITAGENT_ARN
  let reply: AgentReply
  if (localUrl) {
    reply = await invokeLocal(localUrl, payload, runtimeSessionId)
  } else if (arn) {
    reply = await invokeDeployed(arn, payload, runtimeSessionId)
  } else {
    throw new AgentNotConfiguredError(
      "Set AGENTCORE_RUNTIME_AUDITAGENT_ARN (the deployed runtime) or AGENT_URL (a local one).",
    )
  }
  if (reply.isEventStream) return readEventStream(reply.chunks, onStep)
  return parseAgentResponse(JSON.parse(await readText(reply.chunks)))
}

/** The whole body as text. */
async function readText(chunks: AsyncIterable<Uint8Array>): Promise<string> {
  const decoder = new TextDecoder()
  let text = ""
  for await (const chunk of chunks) text += decoder.decode(chunk, { stream: true })
  return text + decoder.decode()
}

/**
 * Read a streamed answer to its end: hand every step to `onStep` as it
 * arrives, and return the answer, the stream's last event.
 */
async function readEventStream(
  chunks: AsyncIterable<Uint8Array>,
  onStep?: (step: AgentStep) => void,
): Promise<AuditAgentResponse> {
  const decoder = new TextDecoder()
  let buffer = ""
  let answer: AuditAgentResponse | undefined
  for await (const chunk of chunks) {
    const { events, rest } = splitSseEvents(buffer + decoder.decode(chunk, { stream: true }))
    buffer = rest
    for (const data of events) {
      const event = parseAgentEvent(JSON.parse(data))
      if (event?.type === "step") onStep?.(event.step)
      if (event?.type === "answer") answer = event.answer
    }
  }
  if (!answer) throw new AgentResponseError("the stream ended without an answer")
  return answer
}

async function invokeLocal(url: string, payload: string, runtimeSessionId: string): Promise<AgentReply> {
  const response = await fetch(`${url.replace(/\/+$/, "")}/invocations`, {
    method: "POST",
    headers: { "Content-Type": "application/json", [SESSION_ID_HEADER]: runtimeSessionId },
    body: payload,
  })
  if (!response.ok) {
    throw new Error(`the local agent answered ${response.status}: ${await response.text()}`)
  }
  if (!response.body) throw new Error("the local agent answered without a body")
  return {
    isEventStream: (response.headers.get("content-type") ?? "").includes(EVENT_STREAM),
    // Node's fetch gives a stream that can be read with `for await`.
    chunks: response.body as unknown as AsyncIterable<Uint8Array>,
  }
}

async function invokeDeployed(arn: string, payload: string, runtimeSessionId: string): Promise<AgentReply> {
  // arn:aws:bedrock-agentcore:<region>:<account>:runtime/<id>: the runtime's own
  // region, so the caller does not need a second variable that could disagree.
  const region = arn.split(":")[3]
  let client = clients.get(region)
  if (!client) {
    const roleArn = process.env.AWS_ROLE_ARN
    client = new BedrockAgentCoreClient({
      region,
      // `undefined` leaves it to the SDK's default chain.
      credentials: roleArn ? awsCredentialsProvider({ roleArn }) : undefined,
    })
    clients.set(region, client)
  }
  // No `accept`: the runtime answers with JSON or with a stream of events, and
  // the response's content type says which.
  const output = await client.send(
    new InvokeAgentRuntimeCommand({
      agentRuntimeArn: arn,
      runtimeSessionId,
      contentType: "application/json",
      payload: new TextEncoder().encode(payload),
    }),
  )
  if (!output.response) throw new Error("the runtime answered without a body")
  return {
    isEventStream: (output.contentType ?? "").includes(EVENT_STREAM),
    // On Node the SDK gives the body as a readable stream of byte chunks.
    chunks: output.response as unknown as AsyncIterable<Uint8Array>,
  }
}
