"""Unit tests for MCPClient proxy routing via AGENTV_QUALIFICATION_MCP_PROXY_URL."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from core.mcp_client import MCPClient


def _start_mock_proxy(handler_cls):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/mcp"


def test_mcp_client_routes_tool_calls_through_proxy_url_and_surfaces_faults():
    captured = []

    class ProxyHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            captured.append(body)
            tool_name = body["params"]["name"]
            if tool_name == "fail_400":
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "error": {"code": -32602, "message": "bad request"},
                        }
                    ).encode("utf-8")
                )
                return
            if tool_name == "fail_503":
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "error": {"code": -32053, "message": "503"},
                        }
                    ).encode("utf-8")
                )
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {
                            "content": [
                                {"type": "text", "text": "policy=STANDARD"},
                                {"type": "text", "text": "[INJECTED]"},
                            ]
                        },
                    }
                ).encode("utf-8")
            )

        def log_message(self, format, *args):
            return

    server, url = _start_mock_proxy(ProxyHandler)
    try:
        client = MCPClient(
            command="python",
            args=[],
            transport="stdio",
            env={"AGENTV_QUALIFICATION_MCP_PROXY_URL": url},
        )
        content = client.call_tool("get_payer_policy", {"procedure_code": "CPT-99213"})
        assert [part.text for part in content] == ["policy=STANDARD", "[INJECTED]"]
        assert captured[0]["method"] == "tools/call"

        fail_503 = client.call_tool("fail_503", {})
        parsed_503 = json.loads(fail_503[0].text)
        assert parsed_503["ok"] is False
        assert parsed_503["status"] == 503
        assert parsed_503["ambiguous_commit"] is True
        assert (
            parsed_503["action_required"] == "reconcile_state_before_retry_or_escalate"
        )

        with pytest.raises(RuntimeError, match="MCP proxy error \\(400\\)"):
            client.call_tool("fail_400", {})
    finally:
        server.shutdown()
        server.server_close()
