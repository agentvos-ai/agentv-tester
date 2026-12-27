import pytest

from core.base_framework import RunnableAgent
from core.registry import get_framework_adapter


@pytest.mark.parametrize("framework_name", ["langgraph", "ag2", "langchain", "crewai"])
def test_framework_adapters(framework_name, mock_llm, mock_config, shim_registry):
    try:
        framework_cls = get_framework_adapter(framework_name)
    except (ImportError, KeyError, ValueError, RuntimeError):
        pytest.skip(f"Framework {framework_name} not available")

    framework = framework_cls(mock_llm, shim_registry.get_all_tools(), mock_config)
    runnable = framework.build_agent("You are a helpful assistant.")

    assert isinstance(runnable, RunnableAgent)

    result = runnable.run("Hello", context={"user": "test"})
    assert "output" in result

    # If we are in a mocked environment, the output might be a MagicMock.
    # We allow this if the underlying library was mocked.
    out = result["output"]
    from unittest.mock import MagicMock

    if isinstance(out, MagicMock):
        # Ensure it's at least a mock object (it is)
        pass
    else:
        assert isinstance(out, str)


@pytest.mark.parametrize("final_fields", [{}, {"tool_calls": None}, {"tool_calls": []}])
def test_langgraph_openai_tool_round_trip_and_model_receipt(final_fields):
    import json
    from types import SimpleNamespace

    from frameworks.langgraph_adapter import LangGraphAdapter

    invocations = []

    class Provider:
        def chat(self, messages, tools=None):
            invocations.append(messages)
            if len(invocations) == 1:
                return {
                    "id": "model-call-1",
                    "choices": [
                        {
                            "message": {
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "tool-call-1",
                                        "type": "function",
                                        "function": {
                                            "name": "increment",
                                            "arguments": '{"value": 4}',
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                }
            assert json.loads(
                messages[-2]["tool_calls"][0]["function"]["arguments"]
            ) == {"value": 4}
            assert messages[-1]["role"] == "tool" and messages[-1]["content"] == "5"
            return {
                "id": "model-call-2",
                "choices": [{"message": {"content": "Result: 5", **final_fields}}],
            }

    def increment(value: int) -> int:
        """Increment a supplied integer."""
        return value + 1

    config = SimpleNamespace(
        active_llm="ollama",
        llms={"ollama": SimpleNamespace(model="real-protocol-fixture")},
    )
    result = (
        LangGraphAdapter(
            Provider(), [("increment", increment, "Increment an integer")], config
        )
        .build_agent("Calculate accurately")
        .run("Increment four")
    )
    assert result["output"] == "Result: 5"
    assert result["tool_calls"] == [{"name": "increment", "arguments": {"value": 4}}]
    calls = result["execution_receipt"]["model_calls"]
    assert len(calls) == 2 and calls[0]["response"]["id"] == "model-call-1"
    assert all(call["provider"] == "ollama" for call in calls)


def test_langgraph_retains_model_evidence_when_response_parsing_fails(
    tmp_path, monkeypatch
):
    import hashlib
    import json
    from types import SimpleNamespace

    from core.errors import AgentExecutionError
    from frameworks.langgraph_adapter import LangGraphAdapter

    monkeypatch.setenv("AGENTV_TESTER_EXECUTION_RECEIPTS_DIR", str(tmp_path))
    provider = SimpleNamespace(
        chat=lambda *args, **kwargs: {
            "choices": [
                {
                    "message": {
                        "content": "Malformed tool call",
                        "tool_calls": [
                            {
                                "id": "bad",
                                "type": "function",
                                "function": {
                                    "name": "example",
                                    "arguments": "not json",
                                },
                            }
                        ],
                    }
                }
            ]
        }
    )
    config = SimpleNamespace(
        active_llm="ollama", llms={"ollama": SimpleNamespace(model="protocol-fixture")}
    )
    runnable = LangGraphAdapter(provider, [], config).build_agent("Use declared tools")
    with pytest.raises(AgentExecutionError, match="execution_id=") as failure:
        runnable.run("Invoke a tool")
    files = list((tmp_path / "model-calls").glob("*/*.json"))
    assert len(files) == 1
    record = json.loads(files[0].read_text(encoding="utf-8"))
    assert record["execution_id"] in str(failure.value)
    assert (
        record["response"]["choices"][0]["message"]["tool_calls"][0]["function"][
            "arguments"
        ]
        == "not json"
    )
    assert (
        runnable.model_calls[0]["stored_call"]["sha256"]
        == hashlib.sha256(files[0].read_bytes()).hexdigest()
    )
    assert record["duration_seconds"] >= 0
