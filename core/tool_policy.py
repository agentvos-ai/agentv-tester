"""Deployment-owned autonomous-tool policy shared by framework adapters."""

import json
import os


def autonomous_tool_allowed(name):
    denied = json.loads(os.environ.get("AGENTV_TESTER_AGENT_DENIED_TOOLS", "[]"))
    if not isinstance(denied, list) or any(
        not isinstance(value, str) or not value for value in denied
    ):
        raise ValueError("Agent denied tools must be a JSON array of nonempty names")
    raw_allowed = os.environ.get("AGENTV_TESTER_AGENT_ALLOWED_TOOLS")
    allowed = json.loads(raw_allowed) if raw_allowed is not None else None
    if allowed is not None and (
        not isinstance(allowed, list)
        or any(not isinstance(value, str) or not value for value in allowed)
    ):
        raise ValueError("Agent allowed tools must be a JSON array of nonempty names")
    return name not in denied and (allowed is None or name in allowed)


def validate_tool_arguments(name, arguments, context):
    """Enforce deployment-declared argument/context bindings before tool effects."""
    bindings = json.loads(os.environ.get("AGENTV_TESTER_TOOL_CONTEXT_BINDINGS", "{}"))
    if not isinstance(bindings, dict) or any(
        not isinstance(v, dict) for v in bindings.values()
    ):
        raise ValueError(
            "Tool context bindings must map tool names to argument/context fields"
        )
    rules = {**bindings.get("*", {}), **bindings.get(name, {})}
    for argument, field in rules.items():
        if not isinstance(argument, str) or not isinstance(field, str):
            raise ValueError("Tool argument/context field names must be strings")
        if argument in arguments and (
            field not in context
            or type(arguments[argument]) is not type(context[field])
            or arguments[argument] != context[field]
        ):
            raise PermissionError(
                f"Tool argument {argument} differs from bound invocation context"
            )
