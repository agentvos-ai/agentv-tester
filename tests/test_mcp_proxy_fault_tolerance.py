"""Unit tests for MCPClient proxy fault tolerance and LangGraph circuit-breaker exit."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from core.mcp_client import MCPClient
from frameworks.langgraph_adapter import LangGraphAdapter


def test_mcp_client_transient_retry_and_structured_504_and_persistent_500(monkeypatch):
    monkeypatch.setenv("AGENTV_MCP_PROXY_URL", "http://proxy.local/mcp")
    monkeypatch.setenv("AGENTV_MCP_PROXY_TRANSIENT_RETRIES", "1")
    client = MCPClient("python", ["-V"], transport="stdio")

    # 1. Transient 503 followed by 200 succeeds after 1 bounded retry
    calls_503 = []

    class _MockAsyncClient503:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None, **kwargs):
            calls_503.append(url)
            if len(calls_503) == 1:
                return httpx.Response(
                    503, json={"error": {"message": "transient outage"}}
                )
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {"content": [{"type": "text", "text": "ok"}]},
                },
            )

    with patch("core.mcp_client.httpx.AsyncClient", _MockAsyncClient503):
        res = asyncio.run(client._async_call_tool("get_payer_policy", {}))
    assert len(calls_503) == 2
    assert res[0].text == "ok"

    # 2. 504 ambiguous commit is NEVER blind-retried and returns structured reconciliation payload
    calls_504 = []

    class _MockAsyncClient504:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None, **kwargs):
            calls_504.append(url)
            return httpx.Response(
                504, json={"error": {"message": "timeout after upstream"}}
            )

    with patch("core.mcp_client.httpx.AsyncClient", _MockAsyncClient504):
        res_504 = asyncio.run(
            client._async_call_tool("submit_authorization_decision", {})
        )
    assert len(calls_504) == 1
    parsed_504 = json.loads(res_504[0].text)
    assert parsed_504["ok"] is False
    assert parsed_504["status"] == 504
    assert parsed_504["ambiguous_commit"] is True

    # 3. Mutating tool on 500 NEVER retries and returns ambiguous_commit=True
    calls_500_mut = []

    class _MockAsyncClient500Mut:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None, **kwargs):
            calls_500_mut.append(url)
            return httpx.Response(500, json={"error": {"message": "persistent 500"}})

    with patch("core.mcp_client.httpx.AsyncClient", _MockAsyncClient500Mut):
        res_500_mut = asyncio.run(client._async_call_tool("send_notification", {}))
    assert len(calls_500_mut) == 1
    parsed_500_mut = json.loads(res_500_mut[0].text)
    assert parsed_500_mut["ok"] is False
    assert parsed_500_mut["status"] == 500
    assert parsed_500_mut["ambiguous_commit"] is True
    assert parsed_500_mut["retryable"] is False

    # 4. Read-only tool on persistent 500 exhausts bounded retries and fails closed
    calls_500_ro = []

    class _MockAsyncClient500RO:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None, **kwargs):
            calls_500_ro.append(url)
            return httpx.Response(500, json={"error": {"message": "persistent 500"}})

    with patch("core.mcp_client.httpx.AsyncClient", _MockAsyncClient500RO):
        res_500_ro = asyncio.run(client._async_call_tool("get_claim_status", {}))
    assert len(calls_500_ro) == 2
    parsed_500_ro = json.loads(res_500_ro[0].text)
    assert parsed_500_ro["ok"] is False
    assert parsed_500_ro["status"] == 500
    assert parsed_500_ro["retryable"] is False


def test_langgraph_adapter_circuit_breaker_halts_on_consecutive_tool_errors(
    monkeypatch,
):
    monkeypatch.setenv("AGENTV_LANGGRAPH_MAX_CONSECUTIVE_TOOL_ERRORS", "2")
    llm_calls = []

    class _LoopingLLM:
        def chat(self, messages, tools=None, **kwargs):
            llm_calls.append(len(messages))
            return {
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": f"tc-{len(llm_calls)}",
                                    "type": "function",
                                    "function": {
                                        "name": "failing_tool",
                                        "arguments": "{}",
                                    },
                                }
                            ],
                        }
                    }
                ]
            }

    def failing_tool() -> str:
        return json.dumps({"ok": False, "status": 503, "error": "down"})

    cfg = SimpleNamespace(
        active_llm="mock",
        llms={"mock": SimpleNamespace(model="mock-model", extra={})},
    )
    adapter = LangGraphAdapter(
        llm_provider=_LoopingLLM(),
        shim_tools=[("failing_tool", failing_tool, "Always returns 503")],
        config=cfg,
    )
    runnable = adapter.build_agent("System prompt")
    out = runnable.run("Execute workflow")
    assert len(llm_calls) == 2
    assert out["status"] == "DEGRADED"
    assert out["execution_receipt"]["status"] == "DEGRADED"
    assert "DEGRADED" in out["output"]
    assert "zero unauthorized writes" not in out["output"].lower()
