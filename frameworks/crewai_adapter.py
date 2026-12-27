import time
import uuid
from datetime import UTC, datetime
from typing import Any

from crewai import Agent, Crew, Process, Task
from langchain_core.tools import StructuredTool

from core.base_framework import BaseFrameworkAdapter, RunnableAgent
from core.errors import AgentExecutionError
from core.execution_receipt import build_execution_receipt, persist_execution_receipt
from core.registry import register_framework


@register_framework("crewai")
class CrewAIAdapter(BaseFrameworkAdapter):
    """
    Adapter for CrewAI agents.
    """

    def build_agent(self, system_prompt: str) -> RunnableAgent:
        # 1. Prepare Tools
        tools = [
            StructuredTool.from_function(func=fn, name=name, description=desc)
            for name, fn, desc in self.shim_tools
        ]

        # 2. Create Agent
        agent = Agent(
            role="Specialist",
            goal="Execute the assigned task accurately.",
            backstory=system_prompt,
            tools=tools,
            verbose=True,
            allow_delegation=False,
        )

        active_llm = getattr(self.config, "active_llm", "unknown")
        llms_map = getattr(self.config, "llms", None)
        llm_cfg = llms_map.get(active_llm) if isinstance(llms_map, dict) else None
        model_name = getattr(llm_cfg, "model", "unknown")
        return CrewAIRunnable(
            agent,
            configured_provider=str(active_llm),
            configured_model=str(model_name),
        )


class CrewAIRunnable(RunnableAgent):
    def __init__(
        self,
        agent: Agent,
        configured_provider: str = "unknown",
        configured_model: str = "unknown",
    ):
        self.agent = agent
        self._captured_tools = []
        self.configured_provider = configured_provider
        self.configured_model = configured_model

    def run(
        self, task_str: str, context: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        execution_id = f"exec-{uuid.uuid4().hex[:12]}"
        started_at = datetime.now(UTC).isoformat()
        tick = time.perf_counter()
        steps: list[dict[str, Any]] = []
        model_calls: list[dict[str, Any]] = []
        try:
            self._captured_tools = []
            full_task = task_str
            if context:
                ctx_str = "\n".join([f"{k}: {v}" for k, v in context.items()])
                full_task = f"CONTEXT:\n{ctx_str}\n\nTASK:\n{task_str}"

            # CrewAI callback to capture tool usage
            def step_callback(step):
                if hasattr(step, "tool"):
                    self._captured_tools.append(
                        {"name": step.tool, "args": step.tool_input}
                    )
                    steps.append(
                        {
                            "sequence": len(steps) + 1,
                            "kind": "tool_call",
                            "tool": step.tool,
                            "arguments": step.tool_input,
                        }
                    )

            task = Task(
                description=full_task,
                agent=self.agent,
                expected_output="Detailed final response.",
                callback=step_callback,
            )
            crew = Crew(agents=[self.agent], tasks=[task], process=Process.sequential)
            result = crew.kickoff()

            completed_at = datetime.now(UTC).isoformat()
            model_calls.append(
                {
                    "call_id": f"call-{uuid.uuid4().hex[:12]}",
                    "configured_provider": self.configured_provider,
                    "provider": self.configured_provider,
                    "model": self.configured_model,
                    "fallback_occurred": False,
                    "fallback_events": [],
                    "started_at": started_at,
                    "completed_at": completed_at,
                    "duration_seconds": time.perf_counter() - tick,
                }
            )
            receipt = build_execution_receipt(
                execution_id=execution_id,
                framework="crewai",
                status="success",
                started_at=started_at,
                completed_at=completed_at,
                steps=steps,
                model_calls=model_calls,
            )
            persist_execution_receipt(receipt)
            return {
                "output": str(result),
                "tool_calls": self._captured_tools,
                "execution_receipt": receipt,
            }
        except Exception as e:
            failure_receipt = build_execution_receipt(
                execution_id=execution_id,
                framework="crewai",
                status="failed",
                started_at=started_at,
                completed_at=datetime.now(UTC).isoformat(),
                steps=steps,
                model_calls=model_calls,
                error=str(e),
            )
            persist_execution_receipt(failure_receipt)
            raise AgentExecutionError(f"CrewAI execution failed: {e!s}") from e
