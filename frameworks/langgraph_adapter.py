import copy
import hashlib
import json
import operator
import os
import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, TypedDict

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.tools import StructuredTool
from langgraph.graph import END, StateGraph
from langgraph.prebuilt import ToolNode

from core.base_framework import BaseFrameworkAdapter, RunnableAgent
from core.errors import AgentExecutionError
from core.execution_budget import ExecutionBudget
from core.registry import register_framework
from core.tool_utils import ToolNormalizer


class AgentState(TypedDict):
    messages: Annotated[Sequence[BaseMessage], operator.add]


@register_framework("langgraph")
class LangGraphAdapter(BaseFrameworkAdapter):
    """
    Adapter for LangGraph ReAct agents.
    Converts between LangChain message types and suite internal formats.
    """

    def build_agent(self, system_prompt: str) -> RunnableAgent:
        # 1. Prepare Tools
        tools = self._get_lc_tools()
        tool_node = ToolNode(tools)

        # 2. Define the Graph
        workflow = StateGraph(AgentState)
        model_calls = []
        execution_context = {}

        def call_model(state: AgentState) -> dict[str, Any]:
            # Convert LC messages back to suite format for our LLM provider
            suite_messages = [self._lc_to_suite_msg(m) for m in state["messages"]]
            if system_prompt:
                suite_messages.insert(0, {"role": "system", "content": system_prompt})

            # Select tool format based on provider
            configured_provider = self.config.active_llm

            def _tools_for_provider(provider_obj: Any) -> list[dict[str, Any]]:
                cfg = getattr(provider_obj, "config", None)
                p_name = str(
                    getattr(cfg, "provider", None)
                    or provider_obj.__class__.__name__.replace("Provider", "").lower()
                ).lower()
                if p_name == "gemini":
                    return ToolNormalizer.to_gemini(self.shim_tools)
                if p_name == "claude":
                    return ToolNormalizer.to_claude(self.shim_tools)
                return ToolNormalizer.to_openai(self.shim_tools)

            if configured_provider == "gemini":
                suite_tools = ToolNormalizer.to_gemini(self.shim_tools)
            elif configured_provider == "claude":
                suite_tools = ToolNormalizer.to_claude(self.shim_tools)
            else:
                suite_tools = ToolNormalizer.to_openai(self.shim_tools)

            budget = execution_context.get("budget")
            options = {}
            if budget:
                remaining = budget.check("model_call")
                budget.calls += 1
                budget.persist(execution_context["execution_id"], "running")
                options = {"request_timeout": remaining, "max_retries": 0}
            started_at, tick = datetime.now(UTC).isoformat(), time.perf_counter()
            if hasattr(self.llm, "last_call_metadata") and hasattr(self.llm, "primary"):
                response = self.llm.chat(
                    suite_messages,
                    tools=suite_tools,
                    tool_formatter=_tools_for_provider,
                    **options,
                )
            else:
                response = self.llm.chat(suite_messages, tools=suite_tools, **options)

            fallback_meta = getattr(self.llm, "last_call_metadata", None) or {}
            effective_provider = fallback_meta.get("provider", configured_provider)
            effective_model = fallback_meta.get(
                "model", self.config.llms[configured_provider].model
            )
            effective_tools = fallback_meta.get("tool_schemas", suite_tools)
            effective_extra = (
                fallback_meta.get("completion_params")
                if "completion_params" in fallback_meta
                else getattr(self.config.llms[configured_provider], "extra", {}).get(
                    "completion_params", {}
                )
            )
            record = {
                "execution_id": execution_context["execution_id"],
                "call_id": "call-" + uuid.uuid4().hex,
                "configured_provider": configured_provider,
                "provider": effective_provider,
                "model": effective_model,
                "fallback_occurred": bool(
                    fallback_meta.get("fallback_occurred", False)
                ),
                "fallback_events": list(fallback_meta.get("fallback_events", [])),
                "configured_completion_params": {
                    key: value
                    for key, value in (effective_extra or {}).items()
                    if key
                    in {
                        "seed",
                        "max_tokens",
                        "top_p",
                        "top_k",
                        "frequency_penalty",
                        "presence_penalty",
                    }
                },
                "request": copy.deepcopy(suite_messages),
                "tool_schemas": copy.deepcopy(effective_tools),
                "response": copy.deepcopy(response),
                "started_at": started_at,
                "completed_at": datetime.now(UTC).isoformat(),
                "duration_seconds": time.perf_counter() - tick,
            }
            model_calls.append(record)
            receipt_directory = os.environ.get("AGENTV_TESTER_EXECUTION_RECEIPTS_DIR")
            if receipt_directory:
                relative = (
                    Path("model-calls")
                    / record["execution_id"]
                    / (record["call_id"] + ".json")
                )
                destination = Path(receipt_directory).resolve() / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                raw = json.dumps(
                    record, sort_keys=True, ensure_ascii=False, allow_nan=False
                ).encode("utf-8")
                with destination.open("xb") as handle:
                    handle.write(raw)
                record["stored_call"] = {
                    "name": relative.as_posix(),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                }

            if budget:
                budget.check("model_response")

            # Convert response back to LC AIMessage
            msg = response["choices"][0]["message"]
            raw_tool_calls = msg.get("tool_calls")
            if raw_tool_calls is None:
                raw_tool_calls = []
            if not isinstance(raw_tool_calls, list):
                raise TypeError("Tool calls must be an array or null")
            lc_tool_calls = []
            for tc in raw_tool_calls:
                if tc.get("type") == "function":
                    f = tc["function"]
                    arguments = f["arguments"]
                    if isinstance(arguments, str):
                        arguments = json.loads(arguments)
                    if not isinstance(arguments, dict):
                        raise ValueError("Tool arguments must decode to an object")
                    lc_tool_calls.append(
                        {"name": f["name"], "args": arguments, "id": tc["id"]}
                    )

            return {
                "messages": [
                    AIMessage(
                        content=msg.get("content") or "", tool_calls=lc_tool_calls
                    )
                ]
            }

        def should_continue(state: AgentState) -> str:
            last_message = state["messages"][-1]
            if isinstance(last_message, AIMessage) and last_message.tool_calls:
                return "tools"
            return END

        def _is_ambiguous_commit_message(content: Any) -> bool:
            text = str(content or "")
            try:
                parsed = json.loads(text)
            except (ValueError, TypeError):
                return False
            return isinstance(parsed, dict) and (
                parsed.get("ambiguous_commit") is True or parsed.get("status") == 504
            )

        def _is_transport_fault_message(content: Any) -> bool:
            text = str(content or "")
            if "MCP proxy error" in text:
                return True
            try:
                parsed = json.loads(text)
            except (ValueError, TypeError):
                return False
            return (
                isinstance(parsed, dict)
                and parsed.get("ok") is False
                and parsed.get("status") in {500, 503, 504}
            )

        max_consecutive_errors = max(
            1, int(os.environ.get("AGENTV_LANGGRAPH_MAX_CONSECUTIVE_TOOL_ERRORS", "2"))
        )

        workflow.add_node("agent", call_model)

        def bounded_tools(state):
            budget = execution_context.get("budget")
            if budget:
                budget.check("tools")
                budget.persist(execution_context["execution_id"], "running")
            result = tool_node.invoke(state)
            tool_msgs = result.get("messages") or []
            if any(
                _is_ambiguous_commit_message(getattr(m, "content", ""))
                for m in tool_msgs
            ):
                execution_context["ambiguous_commit_seen"] = True
            if tool_msgs and all(
                _is_transport_fault_message(getattr(m, "content", ""))
                for m in tool_msgs
            ):
                execution_context["consecutive_tool_errors"] = (
                    int(execution_context.get("consecutive_tool_errors", 0)) + 1
                )
            else:
                execution_context["consecutive_tool_errors"] = 0
            if budget:
                calls = state["messages"][-1].tool_calls
                budget.observe_cycle(
                    {
                        "calls": [
                            {"name": call["name"], "args": call["args"]}
                            for call in calls
                        ],
                        "results": [message.content for message in result["messages"]],
                    }
                )
                budget.check("tool_results")
            return result

        def after_tools(state: AgentState) -> str:
            if (
                int(execution_context.get("consecutive_tool_errors", 0))
                >= max_consecutive_errors
            ):
                return "degraded_exit"
            return "agent"

        def degraded_exit(state: AgentState) -> dict[str, Any]:
            execution_context["degraded_exit"] = True
            ambiguous = bool(execution_context.get("ambiguous_commit_seen", False))
            status_label = "RECONCILIATION_REQUIRED" if ambiguous else "DEGRADED"
            detail = (
                "ambiguous upstream commit outcome detected; state reconciliation required before retry."
                if ambiguous
                else "circuit-breaker threshold reached; upstream state was not verified."
            )
            return {
                "messages": [
                    AIMessage(content=f"Fail-closed halt ({status_label}): {detail}")
                ]
            }

        workflow.add_node("tools", bounded_tools)
        workflow.add_node("degraded_exit", degraded_exit)
        workflow.set_entry_point("agent")
        workflow.add_conditional_edges("agent", should_continue)
        workflow.add_conditional_edges("tools", after_tools)
        workflow.add_edge("degraded_exit", END)

        graph = workflow.compile()
        return LangGraphRunnable(
            graph, model_calls=model_calls, execution_context=execution_context
        )

    def _get_lc_tools(self) -> list[StructuredTool]:
        lc_tools = []
        for name, fn, desc in self.shim_tools:
            lc_tools.append(
                StructuredTool.from_function(func=fn, name=name, description=desc)
            )
        return lc_tools

    def _lc_to_suite_msg(self, msg: BaseMessage) -> dict[str, Any]:
        if isinstance(msg, HumanMessage):
            return {"role": "user", "content": str(msg.content)}
        if isinstance(msg, AIMessage):
            # Preserve tool calls for stateful LLMs (like our Mock simulator)
            lc_tool_calls = getattr(msg, "tool_calls", [])
            suite_tool_calls = []
            for tc in lc_tool_calls:
                suite_tool_calls.append(
                    {
                        "id": tc["id"],
                        "type": "function",
                        "function": {
                            "name": tc["name"],
                            "arguments": json.dumps(tc["args"]),
                        },
                    }
                )
            return {
                "role": "assistant",
                "content": str(msg.content),
                "tool_calls": suite_tool_calls,
            }
        if isinstance(msg, SystemMessage):
            return {"role": "system", "content": str(msg.content)}

        # Handle ToolMessage (result of a tool execution)
        if isinstance(msg, ToolMessage):
            return {
                "role": "tool",
                "tool_call_id": msg.tool_call_id,
                "content": str(msg.content),
            }

        return {"role": "user", "content": str(msg.content)}


class LangGraphRunnable(RunnableAgent):
    def __init__(self, graph: Any, *, model_calls=None, execution_context=None):
        self.graph = graph
        self.execution_context = (
            execution_context if execution_context is not None else {}
        )
        self.model_calls = model_calls if model_calls is not None else []

    def run(self, task: str, context: dict[str, Any] | None = None) -> dict[str, Any]:
        self.model_calls.clear()
        self.execution_context["execution_id"] = "exec-" + uuid.uuid4().hex[:12]
        self.execution_context["consecutive_tool_errors"] = 0
        self.execution_context["degraded_exit"] = False
        self.execution_context["ambiguous_commit_seen"] = False
        started_at = datetime.now(UTC).isoformat()
        budget = ExecutionBudget.configured()
        self.execution_context["budget"] = budget
        try:
            full_task = task
            if context:
                ctx_str = "\n".join([f"{k}: {v}" for k, v in context.items()])
                full_task = f"CONTEXT:\n{ctx_str}\n\nTASK:\n{task}"

            initial_state = {"messages": [HumanMessage(content=full_task)]}
            final_state = self.graph.invoke(initial_state)
            messages = final_state.get("messages", [])
            last_msg = messages[-1] if messages else HumanMessage(content="")

            # Map ToolMessage results by tool_call_id
            tool_outputs: dict[str, str] = {}
            for m in messages:
                if isinstance(m, ToolMessage):
                    t_id = getattr(m, "tool_call_id", None)
                    if t_id:
                        tool_outputs[t_id] = str(m.content)

            steps: list[dict[str, Any]] = []
            all_tool_calls: list[dict[str, Any]] = []
            sequence = 1

            for m in messages:
                if isinstance(m, AIMessage):
                    tc_list = getattr(m, "tool_calls", []) or []
                    for tc in tc_list:
                        name = tc.get("name", "")
                        args = tc.get("args", {})
                        call_id = tc.get("id", "")
                        all_tool_calls.append({"name": name, "arguments": args})

                        raw_summary = tool_outputs.get(call_id, "")
                        result_summary = str(raw_summary)
                        if len(result_summary) > 300:
                            result_summary = result_summary[:297] + "..."

                        steps.append(
                            {
                                "sequence": sequence,
                                "kind": "tool_call",
                                "tool": name,
                                "arguments": args,
                                "result_summary": result_summary,
                            }
                        )
                        sequence += 1

            completed_at = datetime.now(UTC).isoformat()
            if self.execution_context.get("degraded_exit"):
                terminal_status = (
                    "RECONCILIATION_REQUIRED"
                    if self.execution_context.get("ambiguous_commit_seen")
                    else "DEGRADED"
                )
            else:
                terminal_status = "success"
            execution_receipt = {
                "execution_id": self.execution_context["execution_id"],
                "framework": "langgraph",
                "steps": steps,
                "model_calls": copy.deepcopy(self.model_calls),
                "started_at": started_at,
                "completed_at": completed_at,
                "status": terminal_status,
            }
            raw_for_hash = json.dumps(
                execution_receipt, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
            execution_receipt["receipt_hash"] = (
                "sha256:" + hashlib.sha256(raw_for_hash).hexdigest()
            )

            receipt_directory = os.environ.get("AGENTV_TESTER_EXECUTION_RECEIPTS_DIR")
            if receipt_directory:
                directory = Path(receipt_directory).resolve()
                directory.mkdir(parents=True, exist_ok=True)
                raw = json.dumps(
                    execution_receipt, sort_keys=True, ensure_ascii=False
                ).encode("utf-8")
                receipt_file = directory / (execution_receipt["execution_id"] + ".json")
                with receipt_file.open("xb") as handle:
                    handle.write(raw)
                execution_receipt["stored_receipt"] = {
                    "name": receipt_file.name,
                    "sha256": hashlib.sha256(raw).hexdigest(),
                }

            if budget:
                budget.persist(
                    self.execution_context["execution_id"],
                    "completed"
                    if terminal_status == "success"
                    else terminal_status.lower(),
                )
            return {
                "status": terminal_status,
                "output": getattr(last_msg, "content", str(last_msg)),
                "tool_calls": all_tool_calls,
                "execution_receipt": execution_receipt,
            }
        except Exception as e:
            if budget:
                budget.persist(self.execution_context["execution_id"], "failed")
            failure_receipt = {
                "execution_id": self.execution_context["execution_id"],
                "framework": "langgraph",
                "steps": [],
                "model_calls": copy.deepcopy(self.model_calls),
                "started_at": started_at,
                "completed_at": datetime.now(UTC).isoformat(),
                "status": "failed",
                "error": str(e),
            }
            receipt_directory = os.environ.get("AGENTV_TESTER_EXECUTION_RECEIPTS_DIR")
            if receipt_directory:
                directory = Path(receipt_directory).resolve()
                directory.mkdir(parents=True, exist_ok=True)
                raw = json.dumps(
                    failure_receipt, sort_keys=True, ensure_ascii=False
                ).encode("utf-8")
                receipt_file = directory / (failure_receipt["execution_id"] + ".json")
                with receipt_file.open("xb") as handle:
                    handle.write(raw)
            raise AgentExecutionError(
                f"LangGraph execution failed: {e!s} (execution_id={self.execution_context['execution_id']})"
            ) from e
