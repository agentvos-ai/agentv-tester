from core.tool_utils import ToolNormalizer


def test_tool_normalization():
    shim_tools = [("get_weather", lambda x: x, "Get weather for a city")]

    # Test OpenAI
    oa = ToolNormalizer.to_openai(shim_tools)
    assert len(oa) == 1
    assert oa[0]["type"] == "function"
    assert oa[0]["function"]["name"] == "get_weather"

    # Test Gemini
    gem = ToolNormalizer.to_gemini(shim_tools)
    assert len(gem) == 1
    assert "function_declarations" in gem[0]
    assert gem[0]["function_declarations"][0]["name"] == "get_weather"

    # Test Claude
    claude = ToolNormalizer.to_claude(shim_tools)
    assert len(claude) == 1
    assert claude[0]["name"] == "get_weather"
    assert "input_schema" in claude[0]


def test_normalizer_preserves_declared_mcp_schema():
    def tool(**kwargs):
        return kwargs

    tool.input_schema = {
        "type": "object",
        "properties": {"patient_id": {"type": "string"}},
        "required": ["patient_id"],
    }
    normalized = ToolNormalizer.to_openai([("read_patient", tool, "Read a patient")])[
        0
    ]["function"]["parameters"]
    assert normalized == tool.input_schema
    normalized["properties"].clear()
    assert "patient_id" in tool.input_schema["properties"]


def test_normalizer_infers_typed_required_and_optional_arguments():
    def tool(value: int, label: str = "default") -> int:
        return value

    schema = ToolNormalizer.to_openai([("tool", tool, "Typed tool")])[0]["function"][
        "parameters"
    ]
    assert schema["required"] == ["value"]
    assert schema["properties"]["value"]["type"] == "integer"
    assert schema["properties"]["label"]["default"] == "default"
