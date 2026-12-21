import copy
import inspect
from typing import Any, get_type_hints

from pydantic import create_model


class ToolNormalizer:
    """
    Utility to normalize tool definitions between different LLM provider formats.
    Ensures that a single suite-native tool definition can be used across
    OpenAI, Gemini, and Claude seamlessly.
    """

    @staticmethod
    def input_schema(function: Any) -> dict[str, Any]:
        """Preserve an authoritative schema; infer typed arguments only when absent."""
        declared = getattr(function, "input_schema", None)
        if isinstance(declared, dict):
            return copy.deepcopy(declared)
        model = getattr(function, "args_schema", None)
        if isinstance(model, type) and hasattr(model, "model_json_schema"):
            return model.model_json_schema()
        parameters = inspect.signature(function).parameters
        hints = get_type_hints(function)
        fields = {}
        for name, parameter in parameters.items():
            if parameter.kind in (
                inspect.Parameter.VAR_POSITIONAL,
                inspect.Parameter.VAR_KEYWORD,
            ):
                raise ValueError("Variadic tools must declare an input schema")
            default = (
                ...
                if parameter.default is inspect.Parameter.empty
                else parameter.default
            )
            fields[name] = (hints.get(name, Any), default)
        return create_model("ToolArguments", **fields).model_json_schema()

    @staticmethod
    def to_openai(shim_tools: list[tuple[str, Any, str]]) -> list[dict[str, Any]]:
        """Converts suite tools to OpenAI function format."""
        openai_tools = []
        for name, function, desc in shim_tools:
            openai_tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": desc,
                        "parameters": ToolNormalizer.input_schema(function),
                    },
                }
            )
        return openai_tools

    @staticmethod
    def to_gemini(shim_tools: list[tuple[str, Any, str]]) -> list[dict[str, Any]]:
        """Converts suite tools to Google Gemini function_declarations format."""
        declarations = []
        for name, function, desc in shim_tools:
            declarations.append(
                {
                    "name": name,
                    "description": desc,
                    "parameters": {
                        **ToolNormalizer.input_schema(function),
                        "type": "OBJECT",
                    },
                }
            )
        # Gemini expects a list of tool objects, each containing function_declarations
        return [{"function_declarations": declarations}]

    @staticmethod
    def to_claude(shim_tools: list[tuple[str, Any, str]]) -> list[dict[str, Any]]:
        """Converts suite tools to Anthropic Claude tool format."""
        claude_tools = []
        for name, function, desc in shim_tools:
            claude_tools.append(
                {
                    "name": name,
                    "description": desc,
                    "input_schema": ToolNormalizer.input_schema(function),
                }
            )
        return claude_tools
