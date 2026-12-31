import asyncio
import json
import logging
import os
import socket
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client

logger = logging.getLogger(__name__)


_IDEMPOTENT_PREFIXES = (
    "get_",
    "list_",
    "check_",
    "verify_",
    "validate_",
    "search_",
    "read_",
    "detect_",
    "query_",
    "describe_",
    "fetch_",
    "lookup_",
    "status_",
)


def _is_idempotent_tool(name: str) -> bool:
    if name.lower().startswith(_IDEMPOTENT_PREFIXES):
        return True
    raw_extra = os.environ.get("MCP_IDEMPOTENT_TOOLS") or os.environ.get(
        "AGENTV_MCP_PROXY_IDEMPOTENT_TOOLS"
    )
    if raw_extra:
        try:
            extra = json.loads(raw_extra)
            if isinstance(extra, list) and name in extra:
                return True
        except ValueError:
            pass
    return False


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class MCPClient:
    """
    Client wrapper for stdio and SSE-based MCP servers.
    Handles startup, initialization, tool discovery, and tool execution.
    """

    def __init__(
        self,
        command: str,
        args: list[str],
        transport: str = "stdio",
        env: dict[str, str] | None = None,
    ):
        self.command = command
        self.args = args
        self.transport = transport
        self.env = env
        effective_env = env if env is not None else os.environ
        self.proxy_url = (
            effective_env.get("MCP_ENDPOINT_URL")
            or effective_env.get("MCP_PROXY_URL")
            or effective_env.get("AGENTV_QUALIFICATION_MCP_PROXY_URL")
            or effective_env.get("AGENTV_MCP_PROXY_URL")
            or ""
        ).strip() or None
        self.state_namespace = (
            effective_env.get("STATE_NAMESPACE")
            or effective_env.get("AGENTV_TESTER_STATE_NAMESPACE")
            or ""
        ).strip() or None
        self.server_process = None
        self.sse_port = None
        self._loop = None

        if self.proxy_url:
            self.server_params = None
        elif self.transport == "sse":
            self.sse_port = find_free_port()
            # Append sse and port arguments to the server process command line
            self.server_args = self.args + ["sse", f"--port={self.sse_port}"]
            self._start_sse_server()
        else:
            self.server_params = StdioServerParameters(
                command=command, args=args, env=env
            )

    def _start_sse_server(self):
        """Starts the MCP server in SSE mode as a background process and waits for it to be ready."""
        cmd = [self.command] + self.server_args
        logger.info(f"Starting MCP server in SSE mode: {' '.join(cmd)}")
        self.server_process = subprocess.Popen(cmd, env=self.env)
        startup_timeout = float(os.environ.get("MCP_SSE_STARTUP_TIMEOUT_SECONDS", "30"))
        # Poll the server port until it's open, with a configurable startup timeout
        deadline = time.monotonic() + startup_timeout
        while time.monotonic() < deadline:
            if self.server_process.poll() is not None:
                logger.warning(
                    f"SSE server on port {self.sse_port} exited early with code {self.server_process.returncode}."
                )
                return
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.5)
                try:
                    s.connect(("127.0.0.1", self.sse_port))
                    logger.info(f"SSE server is up on port {self.sse_port}")
                    time.sleep(0.5)
                    return
                except (TimeoutError, ConnectionRefusedError):
                    time.sleep(0.2)
        logger.warning(
            f"SSE server on port {self.sse_port} did not start responding in time."
        )

    def close(self):
        """Terminates the background server process if running in SSE mode."""
        if self.server_process:
            logger.info("Terminating SSE MCP server background process.")
            self.server_process.terminate()
            try:
                self.server_process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.server_process.kill()
            self.server_process.wait(timeout=3)
            self.server_process = None

    async def _async_list_tools(self) -> list[dict[str, Any]]:
        if self.proxy_url:
            params: dict[str, Any] = {}
            headers: dict[str, str] = {}
            if self.state_namespace:
                params["_meta"] = {"state_namespace": self.state_namespace}
                headers["X-State-Namespace"] = self.state_namespace
            payload = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/list",
                "params": params,
            }
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(
                    self.proxy_url, json=payload, headers=headers or None
                )
            try:
                body = resp.json()
            except ValueError as exc:
                raise RuntimeError(
                    f"MCP endpoint returned invalid JSON ({resp.status_code})"
                ) from exc
            if resp.status_code >= 400 or (isinstance(body, dict) and "error" in body):
                err = body.get("error") if isinstance(body, dict) else body
                raise RuntimeError(f"MCP endpoint error ({resp.status_code}): {err}")
            tools = (
                body.get("result", {}).get("tools", [])
                if isinstance(body, dict)
                else []
            )
            return [
                {
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "input_schema": tool.get("input_schema") or tool.get("inputSchema"),
                }
                for tool in tools
                if isinstance(tool, dict) and "name" in tool
            ]
        if self.transport == "sse":
            url = f"http://localhost:{self.sse_port}/sse"
            async with (
                sse_client(url) as (read, write),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                response = await session.list_tools()
                return [
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "input_schema": getattr(
                            tool, "input_schema", getattr(tool, "inputSchema", None)
                        ),
                    }
                    for tool in response.tools
                ]
        else:
            async with (
                stdio_client(self.server_params) as (read, write),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                response = await session.list_tools()
                return [
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "input_schema": getattr(
                            tool, "input_schema", getattr(tool, "inputSchema", None)
                        ),
                    }
                    for tool in response.tools
                ]

    async def _async_call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        if self.proxy_url:
            params: dict[str, Any] = {"name": name, "arguments": arguments}
            headers: dict[str, str] = {}
            if self.state_namespace:
                params["_meta"] = {"state_namespace": self.state_namespace}
                headers["X-State-Namespace"] = self.state_namespace
            payload = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": params,
            }
            max_retries = max(
                0,
                int(
                    os.environ.get("MCP_TRANSIENT_RETRIES")
                    or os.environ.get("AGENTV_MCP_PROXY_TRANSIENT_RETRIES", "1")
                ),
            )
            idempotent = _is_idempotent_tool(name)
            effective_retries = max_retries if idempotent else 0
            resp = None
            body: Any = None
            for attempt in range(effective_retries + 1):
                async with httpx.AsyncClient(timeout=30.0) as client:
                    resp = await client.post(
                        self.proxy_url, json=payload, headers=headers or None
                    )
                try:
                    body = resp.json()
                except ValueError as exc:
                    raise RuntimeError(
                        f"MCP proxy returned invalid JSON ({resp.status_code})"
                    ) from exc
                # Retry only read-only/idempotent tools on 500/503; never retry mutating or 504 calls.
                if (
                    idempotent
                    and resp.status_code in {500, 503}
                    and attempt < effective_retries
                ):
                    await asyncio.sleep(0.15 * (attempt + 1))
                    continue
                break
            assert resp is not None
            if resp.status_code == 504 or (
                not idempotent and resp.status_code in {500, 503}
            ):
                err = body.get("error") if isinstance(body, dict) else body
                structured = {
                    "ok": False,
                    "status": resp.status_code,
                    "ambiguous_commit": True,
                    "retryable": False,
                    "tool": name,
                    "error": str(err),
                    "action_required": "reconcile_state_before_retry_or_escalate",
                }
                return [SimpleNamespace(type="text", text=json.dumps(structured))]
            if resp.status_code in {500, 503}:
                err = body.get("error") if isinstance(body, dict) else body
                structured = {
                    "ok": False,
                    "status": resp.status_code,
                    "retryable": False,
                    "tool": name,
                    "error": str(err),
                    "action_required": "escalate_or_abort_fail_closed",
                }
                return [SimpleNamespace(type="text", text=json.dumps(structured))]
            if resp.status_code >= 400 or (isinstance(body, dict) and "error" in body):
                err = body.get("error") if isinstance(body, dict) else body
                raise RuntimeError(f"MCP proxy error ({resp.status_code}): {err}")
            result = body.get("result") if isinstance(body, dict) else body
            if isinstance(result, dict) and isinstance(result.get("content"), list):
                return [
                    SimpleNamespace(**item) if isinstance(item, dict) else item
                    for item in result["content"]
                ]
            return result
        if self.transport == "sse":
            url = f"http://localhost:{self.sse_port}/sse"
            async with (
                sse_client(url) as (read, write),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                response = await session.call_tool(name, arguments)
                return response.content
        else:
            async with (
                stdio_client(self.server_params) as (read, write),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                response = await session.call_tool(name, arguments)
                return response.content

    @staticmethod
    def _run(coroutine):
        """Own each loop; a synchronous call inside an active loop uses a worker."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coroutine)
        with ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(asyncio.run, coroutine).result()

    def list_tools(self) -> list[dict[str, Any]]:
        """Discover tools with deterministic event-loop cleanup."""
        return self._run(self._async_list_tools())

    def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        """Invoke a tool without deadlocking an already running caller loop."""
        return self._run(self._async_call_tool(name, arguments))
