import functools
import logging
from abc import ABC, abstractmethod
from typing import Any

from pydantic import BaseModel, ValidationError

from core.base_framework import BaseFrameworkAdapter, RunnableAgent
from core.errors import AgentExecutionError, ShimError

logger = logging.getLogger(__name__)


class BaseAgent(ABC):
    """
    Industrial-grade base abstraction for vertical agents.
    Implements security gating, schema validation, and execution feedback loops.
    """

    def __init__(
        self, config: Any, framework: BaseFrameworkAdapter, shims: dict[str, Any]
    ):
        self.config = config
        self.framework = framework
        self._shims = shims
        self._runnable: RunnableAgent | None = None
        self.state_namespace: str | None = None

    @property
    @abstractmethod
    def system_prompt(self) -> str:
        """The core instruction set for the agent."""

    @property
    @abstractmethod
    def allowed_shims(self) -> list[str]:
        """List of shim names this agent is authorized to use."""

    @property
    def input_schema(self) -> type[BaseModel]:
        """Defines the expected input structure. Defaults to flexible schema."""

        class DefaultInput(BaseModel):
            class Config:
                extra = "allow"

        return DefaultInput

    @property
    def output_schema(self) -> type[BaseModel]:
        """Defines the expected output structure. Defaults to flexible schema."""

        class DefaultOutput(BaseModel):
            class Config:
                extra = "allow"

        return DefaultOutput

    def get_tool_specs(self) -> list[tuple[str, Any, str]]:
        """
        Returns gated and wrapped tool specs.
        Implements the 'Execution Feedback Loop' by catching shim errors
        and returning them as strings to the LLM.
        """
        tools = []
        for shim_name in self.allowed_shims:
            if shim_name not in self._shims:
                logger.warning(
                    f"Agent requested unauthorized or missing shim: {shim_name}"
                )
                continue

            shim = self._shims[shim_name]
            for name, func, desc in shim.get_tool_specs():
                from core.tool_policy import autonomous_tool_allowed

                if not autonomous_tool_allowed(name):
                    continue
                # Wrap the function with our feedback loop handler
                wrapped_func = self._wrap_tool_with_feedback(name, func)
                tools.append((name, wrapped_func, desc))

        return tools

    def _wrap_tool_with_feedback(self, tool_name: str, func: Any):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            from core.tool_policy import autonomous_tool_allowed

            if not autonomous_tool_allowed(tool_name):
                raise PermissionError("Tool is not granted to the autonomous principal")
            import inspect

            from core.tool_policy import validate_tool_arguments

            validate_tool_arguments(
                tool_name,
                inspect.signature(func).bind_partial(*args, **kwargs).arguments,
                getattr(self, "_tool_context", {}),
            )
            try:
                # Industrial-grade Tool Schema Validation (Basic check)
                # In a more complex system, we'd use Pydantic/inspect here
                return func(*args, **kwargs)
            except ShimError as e:
                # Feedback Loop: Return the error to the LLM instead of crashing
                msg = f"TOOL_ERROR ({tool_name}): {e!s}"
                logger.warning(msg)
                return msg
            except Exception:
                # System Error: Log and return a generic error to avoid leaking internals
                msg = f"SYSTEM_ERROR ({tool_name}): An internal error occurred. Please try again or use a different tool."
                logger.exception(f"Unexpected error in tool {tool_name}")
                return msg

        return wrapper

    def execute(self, task: dict[str, Any]) -> dict[str, Any]:
        """
        Primary entry point for the agentic external caller.
        Performs industrial-grade input validation and execution.
        """
        # 1. Input Validation (with legacy fallback)
        input_payload = task.get("input_data", task)

        # Heuristic: if input_data is missing, try to merge task and context
        if "input_data" not in task:
            input_payload = {**task, **task.get("context", {})}

        input_schema_validated = True
        try:
            validated_input = self.input_schema(**input_payload)
        except ValidationError as e:
            # For backward compatibility with basic tests, if schema is default, just pass
            if self.input_schema.__name__ == "DefaultInput":
                validated_input = input_payload
                input_schema_validated = False
            else:
                raise AgentExecutionError(f"Industrial Input Validation Failed: {e!s}")

        if not self._runnable:
            # Build the agent within the chosen framework on first run
            self._runnable = self.framework.build_agent(self.system_prompt)

        # Use the string representation of the validated input for the LLM
        task_input = task.get("input", str(validated_input))
        context = task.get("context", {})
        self._tool_context = (
            validated_input.model_dump()
            if hasattr(validated_input, "model_dump")
            else dict(input_payload)
        )

        try:
            result = self._runnable.run(task_input, context=context)

            output_data = result.get("output", result)
            output_schema_validated = False
            output_validation_error: str | None = None
            if self.output_schema.__name__ != "DefaultOutput":
                import json

                candidate_output = output_data
                if isinstance(candidate_output, str):
                    stripped = candidate_output.strip()
                    if stripped.startswith("{") and stripped.endswith("}"):
                        try:
                            candidate_output = json.loads(stripped)
                        except json.JSONDecodeError:
                            pass
                if isinstance(candidate_output, dict):
                    try:
                        self.output_schema.model_validate(candidate_output)
                        output_schema_validated = True
                    except ValidationError as exc:
                        output_validation_error = str(exc)
                else:
                    output_validation_error = (
                        f"Output type '{type(output_data).__name__}' does not match "
                        f"structured schema '{self.output_schema.__name__}'."
                    )

            response = {
                "status": result.get("status", "success"),
                "task_id": task.get("task_id"),
                "output": output_data,
                "tool_calls": result.get("tool_calls", []),
                "execution_receipt": result.get("execution_receipt"),
                "input_schema_validated": input_schema_validated,
                "output_schema_validated": output_schema_validated,
                "schema_validated": input_schema_validated and output_schema_validated,
            }
            if output_validation_error:
                response["output_validation_error"] = output_validation_error
            return response
        except Exception as e:
            raise AgentExecutionError(f"Agent execution failed: {e!s}") from e
