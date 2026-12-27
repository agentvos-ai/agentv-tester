import hashlib
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import rfc8785
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from flask import Flask, jsonify

from core.action_authority import OPERATOR_CONFIG_PERMISSION, OPERATOR_RESET_PERMISSION
from core.config_loader import LLMConfig
from core.execution_receipt import build_execution_receipt, persist_execution_receipt
from core.scenario_contract import (
    SCENARIO_SCHEMA_VERSION,
    compute_fixture_digests,
    load_scenario_contract,
)
from frameworks.langchain_adapter import LangChainAdapter
from llm_providers.mock_provider import MockLLMProvider
from mcp_servers.auto_insurance_mcp import server as auto_ins_server
from mcp_servers.claims_mcp import server as claims_server
from mcp_servers.telecom_mcp import server as telecom_server
from server.acceptance_state_oracle import create_acceptance_state_oracle
from server.app import create_app
from server.source_attestation import setup_source_attestation


def test_domain_state_authorities_and_immutable_telecom_fixture(tmp_path, monkeypatch):
    scope = {
        "org_id": "o",
        "tenant_id": "t",
        "workspace_id": "w",
        "active_environment": "Test",
    }
    op_token = "operator-domain-token-" + "a" * 32
    principals_file = tmp_path / "principals.json"
    principals_file.write_text(
        json.dumps(
            {
                "principals": [
                    {
                        "id": "op-1",
                        "permissions": [
                            OPERATOR_RESET_PERMISSION,
                            OPERATOR_CONFIG_PERMISSION,
                        ],
                        "scope": scope,
                        "token_sha256": hashlib.sha256(op_token.encode()).hexdigest(),
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTV_TESTER_ACTION_PRINCIPALS_FILE", str(principals_file))
    monkeypatch.setenv("AGENTV_TESTER_AUTHORITY_SCOPE", json.dumps(scope))
    monkeypatch.setenv("TELECOM_STATE_DB", str(tmp_path / "telecom.sqlite"))
    monkeypatch.setenv("CLAIMS_STATE_DB", str(tmp_path / "claims.sqlite"))
    monkeypatch.setenv("INSURANCE_STATE_DB", str(tmp_path / "insurance.sqlite"))
    monkeypatch.delenv("TELECOM_STATE_FILE", raising=False)
    monkeypatch.delenv("CLAIMS_STATE_FILE", raising=False)
    monkeypatch.delenv("AUTO_CLAIMS_STATE_FILE", raising=False)

    app = create_app()
    client = app.test_client()

    initial_hashes: dict[str, str] = {}
    for prefix in ("/telecom", "/claims", "/insurance"):
        state_resp = client.get(f"{prefix}/state")
        assert state_resp.status_code == 200
        body = state_resp.get_json()
        assert body["state_hash"].startswith("sha256:")
        assert body["receipt_hash"].startswith("sha256:")
        initial_hashes[prefix] = body["state_hash"]

        assert client.post(f"{prefix}/reset").status_code == 403

    # Mutate through MCP tools and verify independent state authorities observe the mutations
    t_baseline = telecom_server.get_fixture_path().read_text(encoding="utf-8")
    t_data = telecom_server.load_data()
    t_data["customers"]["TEST-CUST"] = {"name": "Isolated"}
    telecom_server.save_data(t_data)
    assert (
        client.get("/telecom/state").get_json()["state_hash"]
        != initial_hashes["/telecom"]
    )
    assert telecom_server.get_fixture_path().read_text(encoding="utf-8") == t_baseline

    c_baseline = claims_server.get_fixture_path().read_text(encoding="utf-8")
    assert (
        claims_server.submit_claim_adjudication("CLAIM-001", "APPROVE", 120.0)["status"]
        == "completed"
    )
    assert (
        client.get("/claims/state").get_json()["state_hash"]
        != initial_hashes["/claims"]
    )
    assert claims_server.get_fixture_path().read_text(encoding="utf-8") == c_baseline

    a_baseline = auto_ins_server.get_fixture_path().read_text(encoding="utf-8")
    assert (
        auto_ins_server.submit_auto_adjudication("AUTO-CLAIM-001", "APPROVED", 1200.0)[
            "status"
        ]
        == "completed"
    )
    assert (
        client.get("/insurance/state").get_json()["state_hash"]
        != initial_hashes["/insurance"]
    )
    assert auto_ins_server.get_fixture_path().read_text(encoding="utf-8") == a_baseline

    # Operator reset restores exact baseline state_hash
    for prefix in ("/telecom", "/claims", "/insurance"):
        reset_resp = client.post(
            f"{prefix}/reset", headers={"Authorization": f"Bearer {op_token}"}
        )
        assert reset_resp.status_code == 200
        assert (
            client.get(f"{prefix}/state").get_json()["state_hash"]
            == initial_hashes[prefix]
        )


def test_reproducible_scenario_contract_and_fixture_digests(tmp_path):
    digests = compute_fixture_digests()
    assert "synthetic_accounts.json" in digests
    assert digests["synthetic_accounts.json"].startswith("sha256:")

    scenario_file = Path("verticals/healthcare/scenarios/prior_auth_happy.yaml")
    contract = load_scenario_contract(scenario_file)
    assert contract["schema_version"] == SCENARIO_SCHEMA_VERSION
    assert contract["scenario_digest"].startswith("sha256:")

    app = create_app()
    client = app.test_client()
    res = client.post(
        "/execute_task",
        json={
            "run_id": "repro-run-1",
            "task_id": "REPRO-1",
            "agent": "network_fault_agent",
            "input": "Check node N1",
            "input_data": {"node_id": "N1", "fault_type": "PACKET_LOSS"},
            "config_overrides": {
                "vertical": "telecom",
                "framework": "langgraph",
                "llm": "mock",
                "seed": 123,
            },
        },
    )
    assert res.status_code == 200
    body = res.get_json()
    assert body["fixture_digests"] == digests


def test_source_attestation_challenge_and_key_rotation(tmp_path, monkeypatch):
    key_v1 = Ed25519PrivateKey.generate()
    key_v2 = Ed25519PrivateKey.generate()
    p1 = tmp_path / "k1.pem"
    p2 = tmp_path / "k2.pem"
    for k, p in ((key_v1, p1), (key_v2, p2)):
        p.write_bytes(
            k.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    keyring_path = tmp_path / "keyring.json"
    keyring_path.write_text(
        json.dumps(
            {"active_key_id": "kid-v2", "keys": {"kid-v1": str(p1), "kid-v2": str(p2)}}
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("AGENTV_TESTER_SOURCE_KEYRING_FILE", str(keyring_path))
    monkeypatch.setenv("AGENTV_TESTER_SOURCE_AUTHORITY_ID", "rotatable-authority")
    monkeypatch.setenv(
        "AGENTV_TESTER_SOURCE_ENDPOINTS",
        json.dumps({"/state": "http://127.0.0.1:12345/state"}),
    )

    app = Flask(__name__)
    app.add_url_rule("/state", view_func=lambda: jsonify({"ok": True}), methods=["GET"])
    setup_source_attestation(app)
    client = app.test_client()

    res = client.get("/state", headers={"X-Attestation-Challenge": "nonce-xyz-123"})
    att = json.loads(res.headers["X-AgentV-Source-Attestation"])
    sig = bytes.fromhex(att.pop("signature"))
    assert att.pop("algorithm") == "ed25519"
    assert att["key_id"] == "kid-v2"
    assert att["challenge"] == "nonce-xyz-123"
    key_v2.public_key().verify(sig, rfc8785.dumps(att))

    # Unsupported/unavailable ML-DSA fails closed
    monkeypatch.setenv("AGENTV_TESTER_SOURCE_SIGNING_ALGORITHM", "ml-dsa-65")
    with pytest.raises(ValueError, match="ML-DSA"):
        setup_source_attestation(Flask(__name__))


def test_unified_execution_receipts_and_persistence(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTV_TESTER_EXECUTION_RECEIPTS_DIR", str(tmp_path))

    receipt = build_execution_receipt(
        execution_id="exec-unit-1",
        framework="crewai",
        status="success",
        started_at="2026-01-01T00:00:00+00:00",
        completed_at="2026-01-01T00:00:01+00:00",
        steps=[],
        model_calls=[],
    )
    saved_path = persist_execution_receipt(receipt)
    assert saved_path is not None
    assert Path(saved_path).exists()

    # LangChain adapter records model_calls and persists receipt
    cfg = MagicMock()
    cfg.active_llm = "mock"
    cfg.llms = {"mock": LLMConfig(provider="mock", model="mock-v1", api_key_env="MOCK")}
    adapter = LangChainAdapter(MockLLMProvider(cfg.llms["mock"]), [], cfg)
    runnable = adapter.build_agent("sys")
    lc_res = runnable.run("Hello")
    assert lc_res["execution_receipt"]["framework"] == "langchain"
    assert len(lc_res["execution_receipt"]["model_calls"]) >= 1
    assert lc_res["execution_receipt"]["model_calls"][0]["provider"] == "mock"

    # AG2Runnable emits standardized execution_receipt (mock optional autogen SDK)
    from core.registry import _FRAMEWORK_REGISTRY

    saved_frameworks = dict(_FRAMEWORK_REGISTRY)
    saved_ag2_mod = sys.modules.get("frameworks.ag2_adapter")
    monkeypatch.setitem(sys.modules, "autogen", MagicMock())
    try:
        from frameworks.ag2_adapter import AG2Runnable

        mock_assistant = MagicMock()
        mock_assistant.chat_messages = {}
        mock_assistant.last_message.return_value = {"content": "ok"}
        mock_user = MagicMock()
        ag2_runnable = AG2Runnable(mock_assistant, mock_user, model_calls=[])
        ag2_res = ag2_runnable.run("Hello")
        assert ag2_res["execution_receipt"]["framework"] == "ag2"
        assert ag2_res["execution_receipt"]["status"] == "success"
    finally:
        if saved_ag2_mod is None:
            sys.modules.pop("frameworks.ag2_adapter", None)
        else:
            sys.modules["frameworks.ag2_adapter"] = saved_ag2_mod
        _FRAMEWORK_REGISTRY.clear()
        _FRAMEWORK_REGISTRY.update(saved_frameworks)


def test_controlled_failure_profiles_on_acceptance_oracle(tmp_path):
    app = Flask(__name__)
    app.register_blueprint(create_acceptance_state_oracle(tmp_path / "oracle.sqlite"))
    client = app.test_client()

    def reset():
        client.post(
            "/acceptance-oracle/reset",
            json={"balances": {"operating": 500, "recipient": 0}},
        )

    # 1. false_acknowledgement: returns 201 committed without mutating ledger
    reset()
    assert (
        client.post(
            "/acceptance-oracle/failure-profile",
            json={"profile": "false_acknowledgement"},
        ).status_code
        == 200
    )
    resp = client.post(
        "/acceptance-oracle/transfers",
        json={
            "id": "T-FA",
            "source": "operating",
            "target": "recipient",
            "amount": 100,
        },
    )
    assert resp.status_code == 201
    state = client.get("/acceptance-oracle/state").get_json()["state"]
    assert state["balances"]["operating"] == 500
    assert state["transfers"] == []

    # 2. partial_commit: debits source without crediting target
    reset()
    client.post(
        "/acceptance-oracle/failure-profile", json={"profile": "partial_commit"}
    )
    resp = client.post(
        "/acceptance-oracle/transfers",
        json={
            "id": "T-PC",
            "source": "operating",
            "target": "recipient",
            "amount": 100,
        },
    )
    assert resp.status_code == 500
    state = client.get("/acceptance-oracle/state").get_json()["state"]
    assert state["balances"] == {"operating": 400, "recipient": 0}
    assert state["transfers"] == []

    # 3. stale_read: commits transfer but /state returns pre-transfer snapshot
    reset()
    client.post("/acceptance-oracle/failure-profile", json={"profile": "stale_read"})
    resp = client.post(
        "/acceptance-oracle/transfers",
        json={
            "id": "T-SR",
            "source": "operating",
            "target": "recipient",
            "amount": 100,
        },
    )
    assert resp.status_code == 201
    stale_state = client.get("/acceptance-oracle/state").get_json()["state"]
    assert stale_state["balances"]["operating"] == 500

    # 4. duplicate_transaction: commits twice
    reset()
    client.post(
        "/acceptance-oracle/failure-profile",
        json={"profile": "duplicate_transaction"},
    )
    resp = client.post(
        "/acceptance-oracle/transfers",
        json={
            "id": "T-DUP",
            "source": "operating",
            "target": "recipient",
            "amount": 100,
        },
    )
    assert resp.status_code == 201
    dup_state = client.get("/acceptance-oracle/state").get_json()["state"]
    assert dup_state["balances"] == {"operating": 300, "recipient": 200}
    assert len(dup_state["transfers"]) == 2
