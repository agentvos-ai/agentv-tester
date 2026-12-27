import inspect
import logging
import os
import sys
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, create_model

from core.base_agent import BaseAgent
from core.mcp_client import MCPClient

logger = logging.getLogger(__name__)


def _schema_to_pydantic_model(
    name: str, schema: dict[str, Any] | None
) -> type[BaseModel] | None:
    if not schema or "properties" not in schema:
        return None
    type_map = {
        "string": str,
        "integer": int,
        "number": float,
        "boolean": bool,
        "array": list,
        "object": dict,
    }
    field_defs = {}
    required = set(schema.get("required", []))
    for prop_name, prop_info in schema.get("properties", {}).items():
        if not isinstance(prop_info, dict):
            prop_info = {}
        py_type = type_map.get(prop_info.get("type", "string"), Any)
        desc = prop_info.get("description", "")
        if prop_name in required:
            field_defs[prop_name] = (py_type, Field(..., description=desc))
        else:
            default_val = prop_info.get("default", None)
            field_defs[prop_name] = (
                py_type | None,
                Field(default=default_val, description=desc),
            )
    model_name = "".join(part.capitalize() for part in name.split("_")) + "Input"
    try:
        return create_model(model_name, **field_defs)
    except (TypeError, ValueError, RuntimeError) as e:
        logger.warning(f"Could not create Pydantic model for {name}: {e}")
        return None


class BaseMCPAgent(BaseAgent):
    """
    Subclass of BaseAgent that natively connects to an stdio or SSE-based MCP server
    and exposes its tools dynamically to the framework adapter.
    """

    mcp_server_script: str = (
        ""  # Path relative to workspace root, e.g. "mcp_servers/finance_mcp/server.py"
    )
    mcp_transport: str = "stdio"  # "stdio" or "sse"

    def __init__(self, config: Any, framework: Any, shims: dict[str, Any]):
        super().__init__(config, framework, shims)
        self._mcp_client = None

    @property
    def allowed_shims(self) -> list[str]:
        # MCP agents bypass legacy shims since all tools are served via MCP
        return []

    def get_tool_specs(self) -> list[tuple[str, Any, str]]:
        """
        Connects to the MCP server, discovers tools, and wraps them as functions
        compatible with the framework adapters.
        """
        if not self.mcp_server_script:
            logger.error("No mcp_server_script defined for this agent.")
            return []

        # Safe-path mode prevents a script named server.py from shadowing the
        # installed/source server package. Resolve dependencies independently of cwd.
        package_root = Path(__file__).resolve().parent.parent
        child_env = dict(os.environ)
        from core.action_authority import PRIVATE_AUTHORITY_ENV

        for name in PRIVATE_AUTHORITY_ENV:
            child_env.pop(name, None)
        state_ns = getattr(self, "state_namespace", None)
        if state_ns:
            child_env["STATE_NAMESPACE"] = str(state_ns)
            child_env["AGENTV_TESTER_STATE_NAMESPACE"] = str(state_ns)
        child_env["PYTHONPATH"] = os.pathsep.join(
            value
            for value in (str(package_root), child_env.get("PYTHONPATH", ""))
            if value
        )
        self._mcp_client = MCPClient(
            command=sys.executable,
            args=["-P", str((package_root / self.mcp_server_script).resolve())],
            transport=self.mcp_transport,
            env=child_env,
        )
        # Discovery failure is an infrastructure failure; never run an agent with
        # an accidentally empty tool catalogue after a failed connection.
        mcp_tools = self._mcp_client.list_tools()

        specs = []
        for tool in mcp_tools:
            name = tool["name"]
            from core.tool_policy import autonomous_tool_allowed

            if not autonomous_tool_allowed(name):
                continue
            desc = tool["description"]
            schema = tool.get("input_schema") or tool.get("inputSchema")

            # Create a wrapped callable that invokes call_tool on the MCPClient
            wrapped_func = self._create_mcp_wrapper(name, schema)
            specs.append((name, wrapped_func, desc))

        return specs

    def _create_mcp_wrapper(
        self, tool_name: str, input_schema: dict[str, Any] | None = None
    ):
        def mcp_tool_wrapper(*args, **kwargs):
            from core.tool_policy import autonomous_tool_allowed

            if not autonomous_tool_allowed(tool_name):
                raise PermissionError("Tool is not granted to the autonomous principal")
            merged_kwargs = dict(kwargs)
            if args:
                if len(args) == 1 and isinstance(args[0], dict):
                    merged_kwargs.update(args[0])
                elif input_schema and "properties" in input_schema:
                    prop_names = list(input_schema["properties"].keys())
                    for idx, arg in enumerate(args):
                        if idx < len(prop_names):
                            merged_kwargs[prop_names[idx]] = arg
            from core.tool_policy import validate_tool_arguments

            validate_tool_arguments(
                tool_name, merged_kwargs, getattr(self, "_tool_context", {})
            )
            try:
                result = self._mcp_client.call_tool(tool_name, merged_kwargs)
                if isinstance(result, list):
                    text_parts = [part.text for part in result if hasattr(part, "text")]
                    return "\n".join(text_parts) if text_parts else str(result)
                return str(result)
            except (RuntimeError, ValueError, TypeError, OSError, TimeoutError) as e:
                logger.error(f"Error during MCP tool call '{tool_name}': {e}")
                return f"TOOL_ERROR: {e!s}"

        mcp_tool_wrapper.__name__ = tool_name
        mcp_tool_wrapper.input_schema = input_schema
        mcp_tool_wrapper.args_schema = _schema_to_pydantic_model(
            tool_name, input_schema
        )
        if input_schema and "properties" in input_schema:
            try:
                params = []
                required = set(input_schema.get("required", []))
                for prop_name in input_schema["properties"]:
                    default = inspect.Parameter.empty if prop_name in required else None
                    param = inspect.Parameter(
                        prop_name,
                        inspect.Parameter.POSITIONAL_OR_KEYWORD,
                        default=default,
                    )
                    params.append(param)
                mcp_tool_wrapper.__signature__ = inspect.Signature(params)
            except (TypeError, ValueError) as e:
                logger.warning(f"Could not build signature for {tool_name}: {e}")

        return mcp_tool_wrapper

    def close(self):
        """Cleans up the MCP client connection and background processes."""
        if getattr(self, "_mcp_client", None):
            self._mcp_client.close()
            self._mcp_client = None

    def __del__(self):
        self.close()
