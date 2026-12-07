# -*- coding: utf-8 -*-

from agent_app.agentcore_project.registry import (
    RUNTIME_VERSION,
)
from agent_app.agentcore_project.registry import (
    RuntimeProtocolEnum,
)
from agent_app.agentcore_project.registry import (
    get_runtime_specs,
)

import importlib

from agent_app.paths import PACKAGE_NAME
from agent_app.paths import path_enum
from agent_app.config.api import Config
from agent_app.audit.gate import GateRequest
from agent_app.audit.store import load_audit_store
from agent_app.audit.audit_agent import AuditAgentRequest


def test_runtime_version():
    assert RUNTIME_VERSION == "PYTHON_3_12"


def test_get_runtime_specs(config: Config):
    specs = get_runtime_specs(config)
    assert [spec.name for spec in specs] == ["AuditMcp", "AuditAgent", "CallGate"]
    assert [spec.protocol for spec in specs] == [
        RuntimeProtocolEnum.MCP,
        RuntimeProtocolEnum.HTTP,
        RuntimeProtocolEnum.HTTP,
    ]

    assert [spec.slug for spec in specs] == ["audit-mcp", "audit-agent", "call-gate"]


def test_sample_payloads(config: Config):
    """
    An HTTP runtime gets a request its own model accepts; an MCP server a
    whole JSON-RPC request.
    """
    requests = {"AuditAgent": AuditAgentRequest, "CallGate": GateRequest}
    for spec in get_runtime_specs(config):
        if spec.protocol == RuntimeProtocolEnum.HTTP:
            requests[spec.name].model_validate(spec.sample_payload)
        else:
            assert spec.sample_payload["jsonrpc"] == "2.0"
            assert spec.sample_payload["method"] == "tools/call"


def test_sample_gate_request_is_about_bundled_data(config: Config):
    """The gate's sample request names an agent and a tool the package ships."""
    spec = get_runtime_specs(config)[2]
    store = load_audit_store(path_enum.dir_audit_data)
    agent = store.agents[spec.sample_payload["agent_id"]]
    assert spec.sample_payload["call"]["tool"] in agent.allowed_tools


def test_every_runtime_module_has_its_entry_points(config: Config):
    """Each module has main(), and app for HTTP: what the generated main.py imports."""
    for spec in get_runtime_specs(config):
        module = importlib.import_module(f"{PACKAGE_NAME}.{spec.module}")
        assert callable(module.main)
        if spec.protocol == RuntimeProtocolEnum.HTTP:
            assert module.app is not None


def test_local_ports_and_mcp_runtimes(config: Config):
    """
    Every runtime has its own local port, below the ephemeral range; an agent
    calls only MCP runtimes of the registry, each bound to it in cdk-stack.ts.
    """
    specs = get_runtime_specs(config)
    ports = [spec.local_port for spec in specs]
    assert len(set(ports)) == len(ports)
    assert all(1024 <= port < 32768 for port in ports)
    protocols = {spec.name: spec.protocol for spec in specs}
    content = path_enum.path_agentcore_cdk_stack_ts.read_text(encoding="utf-8")
    for spec in specs:
        if spec.protocol == RuntimeProtocolEnum.MCP:
            assert spec.mcp_runtimes == []
        for mcp_name in spec.mcp_runtimes:
            assert protocols[mcp_name] == RuntimeProtocolEnum.MCP
            line = (
                f"this.application.runtime('{mcp_name}')"
                f".bind(this.application.runtime('{spec.name}'));"
            )
            assert line in content


if __name__ == "__main__":
    from agent_app.tests import run_cov_test

    run_cov_test(
        __file__,
        "agent_app.agentcore_project.registry",
        preview=False,
    )
