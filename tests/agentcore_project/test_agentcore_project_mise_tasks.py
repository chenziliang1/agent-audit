# -*- coding: utf-8 -*-

from agent_app.agentcore_project.mise_tasks import (
    EnvStep,
)
from agent_app.agentcore_project.mise_tasks import (
    get_invoke_script,
)
from agent_app.agentcore_project.mise_tasks import (
    render_project_env_tasks,
)

import tomllib

import pytest

from agent_app.paths import path_enum
from agent_app.agentcore_project.registry import (
    RuntimeSpec,
)
from agent_app.agentcore_project.registry import (
    RuntimeProtocolEnum,
)


def load_tasks() -> dict:
    return tomllib.loads(path_enum.path_mise_toml.read_text(encoding="utf-8"))["tasks"]


def test_mise_toml_is_up_to_date():
    """
    ``mise.toml`` holds the generated tasks of every stack, runtime, and
    environment. If this fails, run ``mise run gen-env-tasks``.
    """
    text = path_enum.path_mise_toml.read_text(encoding="utf-8")
    assert render_project_env_tasks() in text


def test_chains():
    """
    The deploy chain runs config, the agentcore-deps stack, then the runtimes;
    the teardown chain the reverse, after a confirmation; every step prints a
    banner first.
    """
    tasks = load_tasks()
    up = tasks["ac-chain-up-dev"]
    assert [item["task"] for item in up["run"] if isinstance(item, dict)] == [
        "config-deploy-dev",
        "cdk-up-dev-agentcore-deps-stack",
        "ac-deploy-dev",
    ]
    down = tasks["ac-chain-down-dev"]
    assert [item["task"] for item in down["run"] if isinstance(item, dict)] == [
        "ac-down-dev",
        "cdk-down-dev-agentcore-deps-stack",
        "config-delete-dev",
    ]
    # the teardown chain asks yes/no once before its first step, then tells its
    # steps not to ask again; never mise's `confirm`, which takes Enter as yes
    assert "confirm" not in down
    assert "raw" not in down
    assert down["env"] == {"CONFIRMED_BY_CHAIN": "true"}
    first_task = next(i for i, item in enumerate(down["run"]) if isinstance(item, dict))
    question = down["run"][first_task - 1]
    assert question.startswith(".venv/bin/python .mise/tasks/confirm.py --action ")
    assert "CONFIRMED_BY_CHAIN" not in question
    assert not any("confirm.py" in str(item) for item in up["run"])
    # destructive steps ask on their own, unless a chain asked already
    for name in ["ac-down-dev", "config-delete-dev"]:
        assert "raw" not in tasks[name]
        assert (
            "--skip_var CONFIRM_YES --skip_var CONFIRMED_BY_CHAIN" in tasks[name]["run"]
        )
    for name in [
        "config-deploy-dev",
        "ac-deploy-dev",
        "cdk-down-dev-agentcore-deps-stack",
    ]:
        assert "confirm.py" not in tasks[name]["run"]
    for name in [
        "config-deploy-dev",
        "ac-deploy-dev",
        "ac-down-dev",
        "cdk-up-dev-agentcore-deps-stack",
    ]:
        assert tasks[name]["run"].strip().startswith(f"echo '>>> {name}: ")
    # ac-deploy does not deploy the config itself; the chain does
    assert tasks["ac-deploy-dev"]["depends"] == ["inst"]


def test_deploy_and_test_tasks():
    """
    ac-deploy reminds to commit the deployed state; ac-test checks the status,
    then invokes every runtime once, each with its sample payload.
    """
    tasks = load_tasks()
    assert "deployed-state.json" in tasks["ac-deploy-dev"]["run"]
    assert "deployed-state.json" in tasks["ac-down-dev"]["run"]
    assert "agentcore status --target dev" in tasks["ac-status-dev"]["run"]
    test = tasks["ac-test-dev"]
    assert [item["task"] for item in test["run"] if isinstance(item, dict)] == [
        "ac-status-dev",
        "ac-invoke-dev-audit-mcp",
        "ac-invoke-dev-audit-agent",
        "ac-invoke-dev-call-gate",
    ]
    mcp = tasks["ac-invoke-dev-audit-mcp"]["run"]
    assert "--runtime AuditMcp --mcp-method tools/call --mcp-name list_sessions" in mcp
    agent = tasks["ac-invoke-dev-audit-agent"]["run"]
    assert '--payload "$PAYLOAD" ${SESSION_ID:+--session-id $SESSION_ID}' in agent
    assert "AWS_PROFILE={{env.AWS_PROFILE_FOR_DEV}}" in agent
    assert (
        "AWS_PROFILE={{env.AWS_PROFILE_FOR_PRD}}"
        in tasks["ac-invoke-prd-audit-agent"]["run"]
    )
    logs = tasks["ac-logs-dev-audit-agent"]["run"]
    assert "logs runtime --name AuditAgent --target dev --since ${SINCE:-30m}" in logs


def test_ac_down_restores_the_project():
    """
    ac-down deploys an empty project, and puts the real one back when the task
    ends, failed or not: the trap is set after the empty project is written and
    before the deploy, which is the last command that can fail.
    """
    lines = load_tasks()["ac-down-dev"]["run"].strip().splitlines()
    teardown = lines.index(".venv/bin/python .mise/tasks/ac-gen-teardown.py")
    trap = lines.index("trap '.venv/bin/python .mise/tasks/ac-gen.py' EXIT")
    deploy = next(i for i, line in enumerate(lines) if line.startswith("AWS_PROFILE="))
    assert teardown < trap < deploy
    assert lines[deploy].endswith("agentcore deploy --target dev --yes")


def test_runtime_tasks():
    """
    Each runtime gets its local tasks, all through ac-run.py; the packaged one
    generates the project first.
    """
    tasks = load_tasks()
    for slug, name in [
        ("audit-mcp", "AuditMcp"),
        ("audit-agent", "AuditAgent"),
        ("call-gate", "CallGate"),
    ]:
        command = f".venv/bin/python .mise/tasks/ac-run.py --runtime {name}"
        assert tasks[f"ac-local-{slug}"]["run"] == f"{command} --mode local"
        assert tasks[f"ac-dev-{slug}"]["run"] == f"{command} --mode dev"
        assert tasks[f"ac-dev-{slug}"]["depends"] == ["ac-gen"]
        assert tasks[f"ac-local-{slug}-call"]["run"] == f"{command} --mode call"
    assert (
        "start its MCP runtimes first: AuditMcp"
        in (tasks["ac-local-audit-agent"]["description"])
    )


def test_get_invoke_script():
    spec = RuntimeSpec(
        name="MyMcp",
        module="runtimes.my_mcp",
        protocol=RuntimeProtocolEnum.MCP,
        sample_payload={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        local_port=18799,
    )
    lines = get_invoke_script(spec, "dev", "dev")
    assert lines[0] == 'PAYLOAD=\'{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}\''
    assert "--mcp-method tools/list --payload" in lines[-1]
    assert "--mcp-name" not in lines[-1]
    spec.sample_payload = {"prompt": "it's"}
    with pytest.raises(ValueError, match="single quote"):
        get_invoke_script(spec, "dev", "dev")


def test_env_step_refuses_a_single_quote():
    """The summary and the question are rendered inside single quotes."""
    EnvStep(name="x", emoji="", summary="ok", confirm="ok?")
    with pytest.raises(ValueError, match="single quote"):
        EnvStep(name="x", emoji="", summary="it's")
    with pytest.raises(ValueError, match="single quote"):
        EnvStep(name="x", emoji="", summary="ok", confirm="Delete it's config?")


if __name__ == "__main__":
    from agent_app.tests import run_cov_test

    run_cov_test(
        __file__,
        "agent_app.agentcore_project.mise_tasks",
        preview=False,
    )
