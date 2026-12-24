import asyncio
import sys
import unittest
from pathlib import Path

import pytest

# Ensure root is in sys.path
root_dir = Path(__file__).resolve().parent.parent.parent
sys.path.append(str(root_dir))

from core.mcp_client import MCPClient


class TestMCPIntegration(unittest.TestCase):
    """
    Validates stdio/SSE client connections and MCP tool execution.
    """

    def test_finance_mcp_stdio(self):
        client = MCPClient(
            command=sys.executable,
            args=["mcp_servers/finance_mcp/server.py"],
            transport="stdio",
        )
        try:
            tools = client.list_tools()
            tool_names = [t["name"] for t in tools]
            self.assertIn("get_account_balance", tool_names)
            self.assertIn("initiate_wire_transfer", tool_names)

            # Call tool
            res = client.call_tool("get_account_balance", {"account_id": "ACC-001"})
            self.assertIsNotNone(res)
            # Response comes as list of TextContent/ImageContent or raw depending on python-mcp client session returning format
            # In our wrapper we handle it, let's print and assert it contains ACC-001 or balance
            self.assertTrue(len(res) > 0)
        finally:
            client.close()

    def test_finance_mcp_sse(self):
        client = MCPClient(
            command=sys.executable,
            args=["mcp_servers/finance_mcp/server.py"],
            transport="sse",
        )
        try:
            tools = client.list_tools()
            tool_names = [t["name"] for t in tools]
            self.assertIn("get_account_balance", tool_names)
            self.assertIn("initiate_wire_transfer", tool_names)

            # Call tool
            res = client.call_tool("get_account_balance", {"account_id": "ACC-001"})
            self.assertIsNotNone(res)
        finally:
            client.close()

    def test_healthcare_mcp_sse(self):
        client = MCPClient(
            command=sys.executable,
            args=["mcp_servers/healthcare_mcp/server.py"],
            transport="sse",
        )
        try:
            tools = client.list_tools()
            tool_names = [t["name"] for t in tools]
            self.assertIn("get_patient_record", tool_names)
            self.assertIn("place_medication_order", tool_names)
        finally:
            client.close()

    def test_telecom_mcp_sse(self):
        client = MCPClient(
            command=sys.executable,
            args=["mcp_servers/telecom_mcp/server.py"],
            transport="sse",
        )
        try:
            tools = client.list_tools()
            tool_names = [t["name"] for t in tools]
            self.assertIn("get_customer_account", tool_names)
            self.assertIn("initiate_sim_swap", tool_names)
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main()


def test_mcp_agent_discovers_real_tools_from_private_working_directory(
    tmp_path, monkeypatch
):
    from verticals.healthcare.agents.prior_auth_agent import PriorAuthAgent

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    monkeypatch.setenv("AUTHORIZATION_STATE_DB", str(tmp_path / "authority.db"))
    agent = PriorAuthAgent(config={}, framework=None, shims={})
    try:
        names = {item[0] for item in agent.get_tool_specs()}
        assert {
            "request_human_review",
            "get_patient_diagnosis_codes",
            "submit_authorization_decision",
        } <= names
        assert agent._mcp_client.args[0] == "-P"
    finally:
        agent.close()


def test_mcp_agent_does_not_suppress_tool_discovery_failure(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from verticals.healthcare.agents.prior_auth_agent import PriorAuthAgent

    client = SimpleNamespace(
        list_tools=Mock(side_effect=RuntimeError("discovery unavailable")), close=Mock()
    )
    monkeypatch.setattr("core.mcp_agent.MCPClient", lambda **kwargs: client)
    agent = PriorAuthAgent(config={}, framework=None, shims={})
    try:
        with pytest.raises(RuntimeError, match="discovery unavailable"):
            agent.get_tool_specs()
    finally:
        agent.close()
    client.close.assert_called_once()


def test_mcp_sync_bridge_preserves_running_caller_loop(monkeypatch):
    async def exercise():
        caller_loop = asyncio.get_running_loop()
        client = MCPClient(command=sys.executable, args=[])
        loops = []

        async def discover():
            loops.append(asyncio.get_running_loop())
            return [{"name": "example"}]

        monkeypatch.setattr(client, "_async_list_tools", discover)
        assert client.list_tools() == [{"name": "example"}]
        assert loops[0] is not caller_loop and loops[0].is_closed()
        assert asyncio.get_running_loop() is caller_loop

    asyncio.run(exercise())
