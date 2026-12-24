import json
from types import SimpleNamespace

import pytest

from core.execution_budget import ExecutionBudget


@pytest.mark.parametrize("value", [0, -1, True, float("inf"), float("nan")])
def test_invalid_deadlines(value):
    with pytest.raises(ValueError):
        ExecutionBudget(seconds=value, call_seconds=1)


def test_monotonic_deadline_and_changed_results():
    now = [0.0]
    budget = ExecutionBudget(seconds=10, call_seconds=4, clock=lambda: now[0])
    assert budget.check("model") == 4
    budget.observe_cycle({"args": 1, "result": 1})
    budget.observe_cycle({"args": 1, "result": 2})
    now[0] = 8
    assert budget.check("tools") == 2
    now[0] = 10
    with pytest.raises(TimeoutError, match="wall-clock"):
        budget.check("tools")


def test_no_progress_is_consecutive_and_does_not_replay_tools():
    budget = ExecutionBudget(seconds=10, call_seconds=4)
    for result in [1, 1, 2, 2]:
        budget.observe_cycle({"tool": "read", "result": result})
    with pytest.raises(TimeoutError, match="identical consecutive"):
        budget.observe_cycle({"tool": "read", "result": 2})


def test_real_graph_stops_repeating_tools_and_persists_failure(tmp_path, monkeypatch):
    from core.errors import AgentExecutionError
    from frameworks.langgraph_adapter import LangGraphAdapter

    monkeypatch.setenv("AGENTV_TESTER_RUN_TIMEOUT_SECONDS", "10")
    monkeypatch.setenv("AGENTV_TESTER_MODEL_CALL_TIMEOUT_SECONDS", "2")
    monkeypatch.setenv("AGENTV_TESTER_EXECUTION_RECEIPTS_DIR", str(tmp_path))
    calls = []

    class Provider:
        def chat(self, messages, tools=None, **kwargs):
            assert 0 < kwargs["request_timeout"] <= 2
            assert kwargs["max_retries"] == 0
            return {
                "choices": [
                    {
                        "message": {
                            "tool_calls": [
                                {
                                    "id": str(len(calls)),
                                    "type": "function",
                                    "function": {
                                        "name": "read_status",
                                        "arguments": "{}",
                                    },
                                }
                            ]
                        }
                    }
                ]
            }

    def read_status() -> str:
        """Read an unchanged external status."""
        calls.append(1)
        return "pending"

    config = SimpleNamespace(
        active_llm="ollama", llms={"ollama": SimpleNamespace(model="protocol-fixture")}
    )
    graph = LangGraphAdapter(
        Provider(), [("read_status", read_status, "Read status")], config
    ).build_agent("")
    with pytest.raises(AgentExecutionError, match="No-progress"):
        graph.run("Wait for a change")
    assert len(calls) == 3
    progress = json.loads(
        next((tmp_path / "execution-progress").glob("*.json")).read_text()
    )
    assert progress["status"] == "failed" and progress["model_calls"] == 3


def test_provider_uses_bounded_transport_without_retry(monkeypatch):
    from unittest.mock import patch

    from llm_providers.openai_provider import OpenAIProvider

    monkeypatch.setenv("TEST_BUDGET_KEY", "fixture")
    config = SimpleNamespace(
        api_key_env="TEST_BUDGET_KEY",
        base_url="http://127.0.0.1:1/v1",
        extra={},
        model="fixture",
    )
    with patch("llm_providers.openai_provider.OpenAI") as sdk:
        provider = OpenAIProvider(config)
        provider.chat([], request_timeout=1.25, max_retries=0)
        sdk.return_value.with_options.assert_called_once_with(
            timeout=1.25, max_retries=0
        )
        provider.close()
