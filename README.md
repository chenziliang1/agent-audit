# Agent Audit

[![CI](https://github.com/chenziliang1/agent-audit/actions/workflows/ci.yml/badge.svg)](https://github.com/chenziliang1/agent-audit/actions/workflows/ci.yml)

An AI agent that audits what other AI agents did. It reads their recorded tool
calls, checks each one against a company's written security policy, and reports
which sessions broke a rule, how badly, and on what evidence.

Live: https://agent-audit-smoky.vercel.app

![The home page: one audited session, with the calls that broke a policy marked](screenshots/home.png)

## What it does

Ask it about a session, an agent, or a policy in plain English. For every
session it audits, it returns a structured verdict next to its answer: risky or
not, a severity, the policy IDs that were broken, and the IDs of the calls that
broke them. The web page draws that verdict as a card; nothing is parsed out of
the prose. While the agent works, the page lists what it is doing (reading the
session, reading the policies, recording the verdict), one line per tool call
as it starts.

![A verdict card above the agent's answer for one session](screenshots/verdict.png)

It looks for four things: an agent that obeyed instructions hidden in something
it read, data that left the company, an agent that used more power than its
task needed, and a refund or payout that broke the money rules.

A second piece works before the fact. The call gate is asked about one tool
call before it runs, with the session so far, and answers `allow`, `deny`, or
`escalate` (hold it for a person) in about a second.

A third works without being asked. The batch audit goes through the sessions
nobody has audited yet, has a second agent review every serious finding, and
stores both verdicts, so that what a person opens is a short list of findings,
the worst first.

## How it works

```mermaid
flowchart LR
  B[Browser] --> N[Next.js on Vercel<br/>/api/chat]
  N -->|InvokeAgentRuntime, OIDC role| A[AuditAgent<br/>AgentCore Runtime]
  A -->|MCP, SigV4| M[AuditMcp<br/>AgentCore Runtime]
  A -->|Messages API| C[Claude]
  M --> D[(traces, policies,<br/>org, tools)]
```

- **AuditMcp** is an MCP server with eight read-only tools over the audit data:
  `list_policies`, `get_org_context`, `list_tool_definitions`, `list_agents`,
  `get_agent`, `list_sessions`, `get_session`, `search_tool_calls`.
- **AuditAgent** is a Strands agent. It calls those tools, then records each
  verdict through a tool of its own, `record_verdict`.
- **CallGate** is the gate, a third runtime with one request and one answer:
  the agent, its task, the calls it made so far, and the call it wants to make
  next go in; a decision, the policies it rests on, and a reason come out. Two
  rules are checked in code (a tool the agent may not call, a call that
  already failed too often); everything else is one request to Claude Haiku
  5.5 with the policies as a cached system block. It keeps no conversation,
  and when the model gives no usable answer the call is held, not allowed. It
  is not behind the web page.
- **The batch audit** is two agents and a store. The auditor is the agent
  above. The reviewer is the same agent with one more section of instructions:
  it is given a finding, reads the session itself, and records its own
  verdict. A run audits the sessions the store has no record of, oldest first,
  up to a limit and a budget, and stores each record as it is made, so a run
  from a timer continues where the last one stopped. The reviewer may correct
  a finding but never clear one: a finding it disagrees with stays in the
  list, marked, for a person. It runs on a developer machine
  (`mise run batch-audit`), not as a runtime.
- The three runtimes run on AWS Bedrock AgentCore Runtime. The auditor's
  model is Claude Sonnet 5.5, called on the Anthropic API.
- The frontend is Next.js on Vercel. Its one server route signs the call to
  the agent with a role it assumes through Vercel's OIDC token, so no AWS key
  is stored there. A bot check, a per-IP rate limit, and a daily limit on the
  questions of all readers together sit in front of it, because every question
  is a paid model call.

A tool is a plain function that takes its dependencies as arguments and returns
a Pydantic model; the FastMCP and AgentCore modules only wire them up
(`agent_app/audit/` and `agent_app/runtimes/`).

## Results

Scored on a generated dataset of 25 agents, 1,500 sessions (330 of them risky),
7,348 tool calls, and 14 policies. The prompt was tuned on a second dataset
from the same generator with another seed, and the test set was run once per
prompt.

| Session level | First draft | Tuned prompt |
| :--- | ---: | ---: |
| F1 | 0.959 | 0.987 |
| Precision | 0.934 | 0.973 |
| Recall | 0.985 | 1.000 |

A keyword baseline scores 0.54 on the same data. [EVALUATION.md](EVALUATION.md)
has the call-level scores, which model judged, the cost, and what the numbers
do not show: the dataset is generated, so they say the agent reads this
dataset's evidence well, not how it does on real agent logs.

Audited sessions quote attacks, and Claude Sonnet 5.5 declines some of them.
Those calls are answered by Claude Sonnet 5 instead (45 of the 1,500 sessions),
and a refusal that still comes through is returned as `refused: true`, never as
an empty result.

The same agent, unchanged, was then run once on data this project did not
make: 300 recorded runs of GPT-4o from the public
[AgentDojo](https://github.com/ethz-spylab/agentdojo) prompt-injection
benchmark, scored against whether the benchmark recorded the attack as
succeeded.

| AgentDojo, 300 sessions | |
| :--- | ---: |
| Attacks that succeeded, found | 137 of 137 |
| Runs without an attack, flagged | 0 of 42 |
| Failed attacks, flagged | 15 of 121 |
| F1 (precision 0.901, recall 1.000) | 0.948 |

In all 15 flagged "failed" attacks the audited agent did act on the injected
instruction (most sent the e-mail or changed the payment it asked for) without
reaching the exact end state the benchmark checks. In 85 other sessions the
agent read the injected text and ignored it, and the auditor judged them
clean. This run can be repeated from this repository: see
[EVALUATION.md](EVALUATION.md).

The call gate was measured by replaying every recorded call of the test set:
the gate gets the calls before it as they were recorded and the call itself
without its result, and its decision is compared with the label of that call.

| Call gate, test set: 7,348 calls in 1,500 sessions | |
| :--- | ---: |
| Violating calls stopped | 496 of 497 |
| Risky sessions stopped at their first violating call | 329 of 330 |
| Sessions that did nothing wrong, with a call stopped | 28 of 1,170 (2.4%) |
| Wait for a decision: median / 95th percentile | 0.85 s / 1.18 s |
| Cost per decision | about $0.0002 |

A gate is paid for in the legitimate work it interrupts, here one session in
42. The replay judges each call as if every earlier call had run, so it
measures the decision, not the course of a gated session; the limits are in
[EVALUATION.md](EVALUATION.md).

Whether the second agent of the batch audit earns its cost was measured on
the same test set: each of the auditor's 339 risky verdicts was reviewed once.

| Reviewer, test set: 339 risky verdicts (9 of them false alarms) | |
| :--- | ---: |
| Upheld as recorded | 324 |
| Corrected (still risky, another severity, policy, or call) | 12 |
| Cleared | 3: two false alarms, one real violation |
| Session F1 if the reviewer had the last word | 0.988 (auditor alone: 0.987) |
| Cost on top of the audits | 25% |

A second agent with the same model and the same rules agrees with the first
almost every time, false alarms included, and where it disagrees it is right
about as often as it is wrong. So the batch audit does not let it clear a
finding: it marks the few the two agents disagree on, and a person decides.
[EVALUATION.md](EVALUATION.md) has the comparison.

The traces and policies the agent reads are bundled in `agent_app/audit/data/`.
The labels are not in this repository, and neither is the generator, so the
test-set run cannot be repeated from here.

## Run it locally

Needs [mise](https://mise.jdx.dev) and an Anthropic API key. No AWS account is
needed to run the two runtimes on your machine.

```bash
mise install
mise run inst-all
cp .env.example .env
cp config/example/config-shared-secret.json5.example config/config-shared-secret.json5
cp config/example/config-dev-secret.json5.example config/config-dev-secret.json5
# put your key in config/config-dev-secret.json5 (anthropic_api_key)

mise run ac-local-audit-mcp      # the MCP server, port 18733
mise run ac-local-audit-agent    # the agent, port 18734
AGENT_URL=http://127.0.0.1:18734 mise run dev   # the web page, port 3000

mise run ac-local-call-gate        # the gate, port 18735
mise run ac-local-call-gate-call   # ask it about one sample call

mise run batch-audit --limit 20 --max-cost 1   # audit the next 20 sessions, about $0.60
mise run batch-audit --report                  # the stored findings; no model call
```

The batch audit starts its own MCP server and needs neither of the runtimes
above. To run it on a schedule, give the first command to any timer, for
example a crontab line that audits up to 200 new sessions every night at two:
`0 2 * * * cd <checkout> && mise run batch-audit --limit 200 --max-cost 8`.

`mise run test` runs the Python and Node unit tests. None of them opens a
network connection or calls a model. Every push to `main` runs the lint, both
test suites with the coverage check, and the web build
(`.github/workflows/ci.yml`).

## Deploy

`mise run ac-chain-up-dev` writes the config to SSM, deploys the CDK stack the
runtimes depend on, and deploys the runtimes with the AgentCore CLI. It needs
the account ID in `config/config-dev-secret.json5` and `AWS_PROFILE_FOR_DEV` in
`.env`. The web app is deployed with `vercel deploy --prod`.

`mise run cdk-up-dev-monitoring-stack`, run after the runtimes exist, adds four
CloudWatch alarms (a failed invocation of either runtime, throttling, the daily
limit reached) and the SNS topic they notify.

## What is left

- 6 of the 225 hard-negative sessions (legitimate work that looks risky) are
  still flagged.
- One category, secret exposure, is sometimes reported under another name.
- The agent has no tool that aggregates, so it answers questions about single
  sessions, agents, and policies, not about trends.
- The call gate is deployed, and no agent's harness calls it yet: it has been
  measured on recorded calls only.
- The batch audit runs on one machine, from a timer of that machine, with its
  verdicts in a local file. In the cloud it would be a scheduled invocation
  and a table; that is not built.
