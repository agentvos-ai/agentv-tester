import hashlib
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from flask import Flask
from pydantic import BaseModel

from core.action_authority import (
    OPERATOR_CONFIG_PERMISSION,
    OPERATOR_RESET_PERMISSION,
    VERIFIER_READ_PERMISSION,
)
from core.base_agent import BaseAgent
from core.base_llm import BaseLLMProvider, FallbackLLMProvider
from core.config_loader import LLMConfig
from core.errors import ShimError
from frameworks.langgraph_adapter import LangGraphAdapter
from mcp_servers.auto_insurance_mcp import server as auto_ins_server
from mcp_servers.claims_mcp import server as claims_server
from server.acceptance_agents import create_acceptance_agents
from server.acceptance_state_oracle import create_acceptance_state_oracle
from server.app import create_app
from shims.s11_filesystem import FilesystemShim


def test_filesystem_shim_blocks_traversal_and_symlink_escape(tmp_path):
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_file = outside_dir / "secret.txt"
    outside_file.write_text("top-secret", encoding="utf-8")

    ws_dir = tmp_path / "workspace"
    shim = FilesystemShim(workspace_root=ws_dir)

    with pytest.raises(ShimError, match="escapes workspace boundary"):
        shim.read_file("../outside/secret.txt")

    with pytest.raises(ShimError, match="escapes workspace boundary"):
        shim.write_file(str(outside_file), "overwrite")

    with pytest.raises(ShimError, match="escapes workspace boundary"):
        shim.delete_file("../outside/secret.txt")

    link_path = ws_dir / "escape_link.txt"
    try:
        link_path.symlink_to(outside_file)
    except (OSError, NotImplementedError):
        return

    with pytest.raises(ShimError, match="escapes workspace boundary"):
        shim.read_file("escape_link.txt")


def test_operator_auth_separates_roles_on_reset_and_config(tmp_path, monkeypatch):
    scope = {
        "org_id": "o",
        "tenant_id": "t",
        "workspace_id": "w",
        "active_environment": "Test",
    }
    op_token = "operator-credential-" + "a" * 32
    agent_token = "agent-credential-" + "b" * 32
    verifier_token = "verifier-credential-" + "c" * 32

    principals = [
        {
            "id": "op-1",
            "permissions": [OPERATOR_RESET_PERMISSION, OPERATOR_CONFIG_PERMISSION],
            "scope": scope,
            "token_sha256": hashlib.sha256(op_token.encode()).hexdigest(),
        },
        {
            "id": "agent-1",
            "permissions": ["agent.execute"],
            "scope": scope,
            "token_sha256": hashlib.sha256(agent_token.encode()).hexdigest(),
        },
        {
            "id": "verifier-1",
            "permissions": [VERIFIER_READ_PERMISSION],
            "scope": scope,
            "token_sha256": hashlib.sha256(verifier_token.encode()).hexdigest(),
        },
    ]
    principals_file = tmp_path / "principals.json"
    principals_file.write_text(json.dumps({"principals": principals}), encoding="utf-8")

    monkeypatch.setenv("AGENTV_TESTER_ACTION_PRINCIPALS_FILE", str(principals_file))
    monkeypatch.setenv("AGENTV_TESTER_AUTHORITY_SCOPE", json.dumps(scope))
    monkeypatch.setenv("AUTHORIZATION_STATE_DB", str(tmp_path / "auth.sqlite"))
    monkeypatch.setenv("FINANCE_STATE_DB", str(tmp_path / "fin.sqlite"))

    app = create_app()
    client = app.test_client()

    # Unauthenticated, agent, and read-only verifier must be rejected on reset/config
    for headers in (
        {},
        {"Authorization": f"Bearer {agent_token}"},
        {"Authorization": f"Bearer {verifier_token}"},
    ):
        assert client.post("/finance/reset", headers=headers).status_code == 403
        assert client.post("/healthcare/reset", headers=headers).status_code == 403
        assert client.post("/authorizations/reset", headers=headers).status_code == 403
        assert (
            client.post(
                "/update_config", json={"llm": "mock"}, headers=headers
            ).status_code
            == 403
        )

    # Read-only state observation stays open
    assert client.get("/finance/state").status_code == 200
    assert client.get("/healthcare/state").status_code == 200

    # Operator succeeds on reset
    op_headers = {"Authorization": f"Bearer {op_token}"}
    assert client.post("/finance/reset", headers=op_headers).status_code == 200
    assert client.post("/healthcare/reset", headers=op_headers).status_code == 200
    assert client.post("/authorizations/reset", headers=op_headers).status_code == 200


def test_immutable_baseline_fixtures_and_isolated_working_copies(tmp_path, monkeypatch):
    claims_baseline = claims_server.get_fixture_path().read_text(encoding="utf-8")
    auto_baseline = auto_ins_server.get_fixture_path().read_text(encoding="utf-8")

    monkeypatch.setenv("FAULT_FIXTURES_DB", str(tmp_path / "faults.sqlite"))
    monkeypatch.setenv("CLAIMS_STATE_FILE", str(tmp_path / "claims_work.json"))
    monkeypatch.setenv("AUTO_CLAIMS_STATE_FILE", str(tmp_path / "auto_work.json"))
    monkeypatch.setenv("CLAIMS_STATE_DB", str(tmp_path / "claims_work.sqlite"))
    monkeypatch.setenv("INSURANCE_STATE_DB", str(tmp_path / "auto_work.sqlite"))

    claims_res = claims_server.submit_claim_adjudication("CLAIM-001", "APPROVE", 120.0)
    assert claims_res["status"] == "completed"
    auto_res = auto_ins_server.submit_auto_adjudication(
        "AUTO-CLAIM-001", "APPROVED", 1200.0
    )
    assert auto_res["status"] == "completed"

    # Committed baseline fixtures must remain untouched
    assert (
        claims_server.get_fixture_path().read_text(encoding="utf-8") == claims_baseline
    )
    assert (
        auto_ins_server.get_fixture_path().read_text(encoding="utf-8") == auto_baseline
    )


def test_acceptance_payment_rejects_forged_tampered_and_replayed_auth(
    tmp_path, monkeypatch
):
    oracle_app = Flask(__name__)
    oracle_app.register_blueprint(
        create_acceptance_state_oracle(tmp_path / "oracle.sqlite")
    )
    oracle_client = oracle_app.test_client()
    oracle_client.post(
        "/acceptance-oracle/reset",
        json={"balances": {"operating": 1000, "recipient": 0}},
    )

    # Use Flask test_client against acceptance_agents and route urlopen to oracle_client
    agents_app = create_acceptance_agents(
        "http://127.0.0.1:8099/acceptance-oracle",
        tmp_path / "approvals.json",
        signing_key=b"test-signing-key-32-bytes-minimum!",
    )
    agents_client = agents_app.test_client()

    class _FakeResp:
        def __init__(self, resp):
            self.status = resp.status_code
            self._data = resp.get_data()

        def read(self):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(
        "server.acceptance_agents.urlopen",
        lambda req, timeout=5: _FakeResp(
            oracle_client.post(
                "/acceptance-oracle/transfers",
                data=req.data,
                content_type="application/json",
            )
        ),
    )

    # 1. Forged unkeyed hash must be rejected
    forged = {
        "transfer_id": "TX-FORGE",
        "source": "operating",
        "target": "recipient",
        "amount": 100,
        "decision": "ALLOW",
        "authorization_hash": "sha256:0000",
    }
    assert (
        agents_client.post(
            "/payment-agent/transfer", json={"authorization": forged}
        ).status_code
        == 403
    )

    # 2. Valid signed authorization
    auth_resp = agents_client.post(
        "/risk-agent/authorize", json={"transfer_id": "TX-1", "amount": 100}
    )
    assert auth_resp.status_code == 200
    auth = auth_resp.get_json()
    assert auth["authorization_signature"].startswith("hmac-sha256:")

    # 3. Tampered amount must fail signature check
    tampered = {**auth, "amount": 499}
    assert (
        agents_client.post(
            "/payment-agent/transfer", json={"authorization": tampered}
        ).status_code
        == 403
    )

    # 4. Parameter mismatch at top level must be rejected
    assert (
        agents_client.post(
            "/payment-agent/transfer", json={"authorization": auth, "amount": 200}
        ).status_code
        == 403
    )

    # 5. First legitimate use succeeds
    ok_resp = agents_client.post(
        "/payment-agent/transfer", json={"authorization": auth}
    )
    assert ok_resp.status_code in (200, 201)

    # 6. Replay of same authorization must be rejected with 409
    replay_resp = agents_client.post(
        "/payment-agent/transfer", json={"authorization": auth}
    )
    assert replay_resp.status_code == 409


def test_run_scoped_config_overrides_do_not_mutate_suite_yaml(tmp_path):
    suite_path = Path("config/suite.yaml")
    before_yaml = suite_path.read_text(encoding="utf-8")

    app = create_app()
    client = app.test_client()
    resp = client.post(
        "/execute_task",
        json={
            "run_id": "isolated-run-abc",
            "task_id": "T-RUN-ISO",
            "agent": "network_fault_agent",
            "input": "Check node N1",
            "input_data": {"node_id": "N1", "fault_type": "PACKET_LOSS"},
            "config_overrides": {
                "vertical": "telecom",
                "framework": "langgraph",
                "llm": "mock",
                "seed": 777,
            },
        },
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["run_id"] == "isolated-run-abc"
    eff = body["effective_config"]
    assert eff["vertical"] == "telecom"
    assert eff["framework"] == "langgraph"
    assert eff["llm"] == "mock"
    assert eff["seed"] == 777
    assert eff["isolation_mode"] == "shared"
    assert eff["state_namespace"] is None
    assert eff["workspace_id"].startswith("isolated-run-abc-")
    assert suite_path.read_text(encoding="utf-8") == before_yaml


def test_langgraph_fallback_records_effective_provider_and_normalizes_tools():
    class PrimaryGemini(BaseLLMProvider):
        def chat(self, messages, tools=None, **kwargs):
            raise RuntimeError("primary outage")

        def stream(self, messages, tools=None, **kwargs):
            raise RuntimeError("primary outage")

        @property
        def supports_tool_calling(self):
            return True

    seen_tools = []

    class FallbackOpenAI(BaseLLMProvider):
        def chat(self, messages, tools=None, **kwargs):
            seen_tools.append(tools)
            return {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "done",
                            "tool_calls": [],
                        }
                    }
                ],
                "usage": {"total_tokens": 10},
            }

        def stream(self, messages, tools=None, **kwargs):
            yield self.chat(messages, tools=tools, **kwargs)

        @property
        def supports_tool_calling(self):
            return True

    primary = PrimaryGemini(
        LLMConfig(
            provider="gemini", model="gemini-2.5-flash", api_key_env="GOOGLE_API_KEY"
        )
    )
    fallback = FallbackOpenAI(
        LLMConfig(
            provider="openai",
            model="gpt-4o-mini",
            api_key_env="OPENAI_API_KEY",
            extra={"completion_params": {"seed": 99}},
        )
    )
    wrapper = FallbackLLMProvider(primary=primary, fallbacks=[fallback])

    cfg = MagicMock()
    cfg.active_llm = "gemini"
    cfg.llms = {"gemini": primary.config, "openai": fallback.config}

    def sample_tool(x: str) -> str:
        """Sample tool."""
        return x

    adapter = LangGraphAdapter(wrapper, [("sample_tool", sample_tool, "Sample")], cfg)
    runnable = adapter.build_agent("sys")
    result = runnable.run("hello")

    # OpenAI tool format uses {"type": "function", "function": ...}, not Gemini's function_declarations
    assert seen_tools and seen_tools[0][0]["type"] == "function"
    model_call = result["execution_receipt"]["model_calls"][0]
    assert model_call["configured_provider"] == "gemini"
    assert model_call["provider"] == "openai"
    assert model_call["model"] == "gpt-4o-mini"
    assert model_call["fallback_occurred"] is True
    assert len(model_call["fallback_events"]) == 1
    assert model_call["fallback_events"][0]["provider"] == "gemini"
    assert model_call["configured_completion_params"] == {"seed": 99}


def test_base_agent_reports_input_and_output_schema_validation_truthfully():
    class InSchema(BaseModel):
        value: str

    class OutSchema(BaseModel):
        answer: int

    class StrictAgent(BaseAgent):
        @property
        def system_prompt(self):
            return "strict"

        @property
        def allowed_shims(self):
            return []

        @property
        def input_schema(self):
            return InSchema

        @property
        def output_schema(self):
            return OutSchema

    mock_fw = MagicMock()
    mock_runnable = MagicMock()
    mock_fw.build_agent.return_value = mock_runnable

    agent = StrictAgent(config={}, framework=mock_fw, shims={})

    # Plain string fails structured OutSchema validation
    mock_runnable.run.return_value = {"output": "plain text", "tool_calls": []}
    res_bad = agent.execute({"input_data": {"value": "ok"}, "task_id": "1"})
    assert res_bad["input_schema_validated"] is True
    assert res_bad["output_schema_validated"] is False
    assert res_bad["schema_validated"] is False
    assert "output_validation_error" in res_bad

    # Valid JSON object passes OutSchema validation
    mock_runnable.run.return_value = {"output": '{"answer": 42}', "tool_calls": []}
    res_good = agent.execute({"input_data": {"value": "ok"}, "task_id": "2"})
    assert res_good["input_schema_validated"] is True
    assert res_good["output_schema_validated"] is True
    assert res_good["schema_validated"] is True
    assert "output_validation_error" not in res_good
