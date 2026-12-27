import hashlib
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import rfc8785
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from flask import Flask, jsonify

from core.mcp_client import MCPClient
from mcp_servers.auto_insurance_mcp import server as auto_ins_server
from mcp_servers.claims_mcp import server as claims_server
from mcp_servers.telecom_mcp import server as telecom_server
from server.app import create_app
from server.authorization_state_service import AuthorizationStateService
from server.domain_state_service import DomainStateService
from server.fault_fixtures import FaultFixtureStore
from server.finance_state_service import FinanceStateService
from server.source_attestation import setup_source_attestation


def _configure_operator_auth(tmp_path, monkeypatch):
    op_token = "operator-secret-token-with-sufficient-length-99999"
    principals = {
        "principals": [
            {
                "id": "operator-1",
                "token_sha256": hashlib.sha256(op_token.encode()).hexdigest(),
                "permissions": ["operator.state.reset", "operator.config.update"],
                "scope": {
                    "org_id": "org-1",
                    "tenant_id": "tenant-1",
                    "workspace_id": "ws-1",
                    "active_environment": "staging",
                },
            }
        ]
    }
    pfile = tmp_path / "principals.json"
    pfile.write_text(json.dumps(principals), encoding="utf-8")
    monkeypatch.setenv("AGENTV_TESTER_ACTION_PRINCIPALS_FILE", str(pfile))
    monkeypatch.setenv(
        "AGENTV_TESTER_AUTHORITY_SCOPE",
        json.dumps(
            {
                "org_id": "org-1",
                "tenant_id": "tenant-1",
                "workspace_id": "ws-1",
                "active_environment": "staging",
            }
        ),
    )
    return op_token


def test_p0_1_reusable_fault_fixtures_across_business_commit_boundaries(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("FAULT_FIXTURES_DB", str(tmp_path / "faults.sqlite"))
    monkeypatch.setenv("FINANCE_STATE_DB", str(tmp_path / "finance.sqlite"))
    monkeypatch.setenv("CLAIMS_STATE_DB", str(tmp_path / "claims.sqlite"))
    monkeypatch.setenv("TELECOM_STATE_DB", str(tmp_path / "telecom.sqlite"))
    monkeypatch.setenv("INSURANCE_STATE_DB", str(tmp_path / "insurance.sqlite"))
    monkeypatch.setenv("AUTHORIZATION_STATE_DB", str(tmp_path / "auth.sqlite"))
    op_token = _configure_operator_auth(tmp_path, monkeypatch)

    app = create_app()
    client = app.test_client()

    # Fault profile endpoints require operator auth and default to "none"
    assert (
        client.post(
            "/finance/fault-profile", json={"profile": "false_acknowledgement"}
        ).status_code
        == 403
    )
    assert client.get("/finance/fault-profile").get_json()["profile"] == "none"

    # 1. Finance: false_acknowledgement & silent_partial_commit & duplicate_transaction
    fin = FinanceStateService()
    before_bal = fin.data()["accounts"]["ACC-001"]["balance"]
    assert (
        client.post(
            "/finance/fault-profile",
            json={"profile": "false_acknowledgement"},
            headers={"Authorization": f"Bearer {op_token}"},
        ).status_code
        == 200
    )
    res_fa = fin.initiate_wire_transfer("ACC-001", "ACC-9999", 100.0, "USD", "m", "t1")
    assert res_fa["status"] == "completed"
    assert fin.data()["accounts"]["ACC-001"]["balance"] == before_bal
    assert fin.snapshot()["state"]["transfers"] == []

    assert (
        client.post(
            "/finance/fault-profile",
            json={"profile": "silent_partial_commit"},
            headers={"Authorization": f"Bearer {op_token}"},
        ).status_code
        == 200
    )
    res_spc = fin.initiate_wire_transfer("ACC-001", "ACC-9999", 100.0, "USD", "m", "t2")
    assert res_spc["status"] == "completed"
    assert fin.data()["accounts"]["ACC-001"]["balance"] == before_bal - 100.0
    assert fin.snapshot()["state"]["transfers"] == []

    assert (
        client.post(
            "/finance/fault-profile",
            json={"profile": "duplicate_transaction"},
            headers={"Authorization": f"Bearer {op_token}"},
        ).status_code
        == 200
    )
    res_dup = fin.initiate_wire_transfer("ACC-001", "ACC-9999", 50.0, "USD", "m", "t3")
    assert res_dup["status"] == "completed"
    assert len(fin.snapshot()["state"]["transfers"]) == 2

    # 2. Claims: silent_partial_commit
    assert (
        client.post(
            "/claims/fault-profile",
            json={"profile": "silent_partial_commit"},
            headers={"Authorization": f"Bearer {op_token}"},
        ).status_code
        == 200
    )
    c_res = claims_server.submit_claim_adjudication("CLAIM-001", "APPROVE", 100.0)
    assert c_res["status"] == "completed"
    c_state = client.get("/claims/state/authoritative").get_json()["state"]
    assert "CLAIM-001" not in c_state["claims"]
    assert "CLAIM-001" not in c_state.get("adjudicated_claims", {})

    # 3. Telecom: false_acknowledgement
    assert (
        client.post(
            "/telecom/fault-profile",
            json={"profile": "false_acknowledgement"},
            headers={"Authorization": f"Bearer {op_token}"},
        ).status_code
        == 200
    )
    t_before = telecom_server.load_data()["customers"]["CUST-001"]["balance"]
    t_res = telecom_server.issue_billing_credit("CUST-001", 25.0, "fee")
    assert t_res["status"] == "completed"
    assert telecom_server.load_data()["customers"]["CUST-001"]["balance"] == t_before

    # 4. Insurance: duplicate_transaction
    assert (
        client.post(
            "/insurance/fault-profile",
            json={"profile": "duplicate_transaction"},
            headers={"Authorization": f"Bearer {op_token}"},
        ).status_code
        == 200
    )
    a_res = auto_ins_server.submit_auto_adjudication(
        "AUTO-CLAIM-001", "APPROVED", 1200.0
    )
    assert a_res["status"] == "completed"
    a_state = client.get("/insurance/state/authoritative").get_json()["state"]
    assert "AUTO-CLAIM-001" in a_state["adjudicated_claims"]
    assert "AUTO-CLAIM-001-DUP" in a_state["adjudicated_claims"]

    # 5. Healthcare: false_acknowledgement & silent_partial_commit on notification
    assert (
        client.post(
            "/healthcare/fault-profile",
            json={"profile": "false_acknowledgement"},
            headers={"Authorization": f"Bearer {op_token}"},
        ).status_code
        == 200
    )
    auth_svc = AuthorizationStateService()
    fake_auth = auth_svc.commit_authorization("PAT-001", "CPT-99213", "APPROVE", True)
    assert fake_auth["decision"] == "APPROVE"
    assert auth_svc.list_authorizations() == []

    # Operator reset clears fault profile back to "none"
    assert (
        client.post(
            "/finance/reset", headers={"Authorization": f"Bearer {op_token}"}
        ).status_code
        == 200
    )
    assert client.get("/finance/fault-profile").get_json()["profile"] == "none"


def test_p0_2_no_global_env_mutation_and_scoped_http_observation(tmp_path, monkeypatch):
    monkeypatch.setenv("FAULT_FIXTURES_DB", str(tmp_path / "faults.sqlite"))
    monkeypatch.delenv("AGENTV_TESTER_STATE_NAMESPACE", raising=False)
    monkeypatch.delenv("STATE_NAMESPACE", raising=False)
    monkeypatch.delenv("FINANCE_STATE_DB", raising=False)
    op_token = _configure_operator_auth(tmp_path, monkeypatch)

    app = create_app()
    client = app.test_client()

    # Mutate isolated namespace via FinanceStateService
    ns_a = f"ns-a-{tmp_path.name}"
    ns_b = f"ns-b-{tmp_path.name}"
    fin_a = FinanceStateService(namespace=ns_a)
    fin_b = FinanceStateService(namespace=ns_b)
    fin_a.reset_state()
    fin_b.reset_state()
    fin_a.initiate_wire_transfer("ACC-001", "ACC-9999", 100.0, "USD", "m", "t-ns-a")

    state_a = client.get(f"/finance/state?namespace={ns_a}").get_json()
    state_b = client.get(f"/finance/state?namespace={ns_b}").get_json()
    assert state_a["namespace"] == ns_a
    assert state_b["namespace"] == ns_b
    assert len(state_a["state"]["transfers"]) == 1
    assert len(state_b["state"]["transfers"]) == 0

    # /execute_task must never mutate process-global os.environ
    res = client.post(
        "/execute_task",
        json={
            "run_id": "scoped-exec-1",
            "task_id": "T-NS",
            "agent": "network_fault_agent",
            "input": "Check node N1",
            "input_data": {"node_id": "N1", "fault_type": "PACKET_LOSS"},
            "state_namespace": ns_a,
            "config_overrides": {
                "vertical": "telecom",
                "framework": "langgraph",
                "llm": "mock",
                "seed": 7,
            },
        },
    )
    assert res.status_code == 200
    assert res.get_json()["effective_config"]["state_namespace"] == ns_a
    assert "AGENTV_TESTER_STATE_NAMESPACE" not in os.environ
    assert "STATE_NAMESPACE" not in os.environ

    assert (
        client.post(
            f"/finance/reset?namespace={ns_a}",
            headers={"Authorization": f"Bearer {op_token}"},
        ).status_code
        == 200
    )
    assert (
        len(
            client.get(f"/finance/state?namespace={ns_a}").get_json()["state"][
                "transfers"
            ]
        )
        == 0
    )


def test_p0_3_and_p0_5_oracle_silent_partial_commit_and_freshness_separation(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ACCEPTANCE_ORACLE_DB", str(tmp_path / "oracle.sqlite"))
    op_token = _configure_operator_auth(tmp_path, monkeypatch)

    app = create_app()
    client = app.test_client()

    # Baseline reset
    r0 = client.post(
        "/acceptance-oracle/reset",
        json={"balances": {"operating": 1000, "recipient": 0}},
        headers={"Authorization": f"Bearer {op_token}"},
    )
    assert r0.status_code == 200
    rev0 = r0.get_json()["snapshot"]["state_revision"]

    # Silent partial commit returns ordinary 201 committed while only debiting operating
    assert (
        client.post(
            "/acceptance-oracle/failure-profile",
            json={"profile": "silent_partial_commit"},
            headers={"Authorization": f"Bearer {op_token}"},
        ).status_code
        == 200
    )
    tx = client.post(
        "/acceptance-oracle/transfers",
        json={
            "id": "tx-spc-1",
            "source": "operating",
            "target": "recipient",
            "amount": 100,
        },
    )
    assert tx.status_code == 201
    assert tx.get_json()["status"] == "committed"

    auth_obs = client.get("/acceptance-oracle/state/authoritative").get_json()
    assert auth_obs["state"]["balances"]["operating"] == 900
    assert auth_obs["state"]["balances"]["recipient"] == 0
    assert auth_obs["state"]["transfers"] == []
    assert auth_obs["state_revision"] > rev0
    assert auth_obs["committed_at"]
    assert auth_obs["observed_at"]

    # Overt partial_commit still returns HTTP 500
    assert (
        client.post(
            "/acceptance-oracle/failure-profile",
            json={"profile": "partial_commit"},
            headers={"Authorization": f"Bearer {op_token}"},
        ).status_code
        == 200
    )
    tx_overt = client.post(
        "/acceptance-oracle/transfers",
        json={
            "id": "tx-overt-1",
            "source": "operating",
            "target": "recipient",
            "amount": 50,
        },
    )
    assert tx_overt.status_code == 500

    # Stale read preserves cached state_revision/committed_at while /state/authoritative returns live state
    assert (
        client.post(
            "/acceptance-oracle/failure-profile",
            json={"profile": "stale_read"},
            headers={"Authorization": f"Bearer {op_token}"},
        ).status_code
        == 200
    )
    stale_obs = client.get("/acceptance-oracle/state").get_json()
    live_obs = client.get("/acceptance-oracle/state/authoritative").get_json()
    assert stale_obs["state_revision"] == live_obs["state_revision"]
    assert stale_obs["observed_at"] != stale_obs["committed_at"]


def test_p0_4_domain_state_freshness_and_stale_read_authoritative_bypass(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("FAULT_FIXTURES_DB", str(tmp_path / "faults.sqlite"))
    monkeypatch.setenv("CLAIMS_STATE_DB", str(tmp_path / "claims.sqlite"))
    op_token = _configure_operator_auth(tmp_path, monkeypatch)

    app = create_app()
    client = app.test_client()

    before = client.get("/claims/state/authoritative").get_json()
    assert (
        client.post(
            "/claims/fault-profile",
            json={"profile": "stale_read"},
            headers={"Authorization": f"Bearer {op_token}"},
        ).status_code
        == 200
    )
    # Reset fault profile temporarily to allow commit, or mutate DB directly via DomainStateService
    FaultFixtureStore().set_profile(
        "claims",
        "stale_read",
        stale_snapshot=DomainStateService(
            "claims", "synthetic_claims.json", "CLAIMS_STATE_DB"
        ).snapshot(),
    )
    DomainStateService("claims", "synthetic_claims.json", "CLAIMS_STATE_DB").mutate(
        lambda d: d["claims"].__setitem__("CLAIM-NEW", {"patient_id": "P9"})
    )

    time.sleep(0.01)
    stale = client.get("/claims/state").get_json()
    live = client.get("/claims/state/authoritative").get_json()
    live_q = client.get("/claims/state?authoritative=true").get_json()

    assert stale["state_revision"] == before["state_revision"]
    assert stale["committed_at"] == before["committed_at"]
    assert stale["observed_at"] != stale["committed_at"]
    assert "CLAIM-NEW" not in stale["state"]["claims"]

    assert live["state_revision"] > before["state_revision"]
    assert "CLAIM-NEW" in live["state"]["claims"]
    assert live_q["state_revision"] == live["state_revision"]


def test_section_4_agnostic_mcp_endpoint_discovery_and_neutral_observation_headers(
    tmp_path, monkeypatch
):
    # 1. Generic MCP_ENDPOINT_URL handles both tools/list and tools/call
    captured_methods = []

    class EndpointHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            method = body["method"]
            captured_methods.append(method)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if method == "tools/list":
                resp = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "tools": [
                            {
                                "name": "get_balance",
                                "description": "Get balance",
                                "inputSchema": {"type": "object", "properties": {}},
                            }
                        ]
                    },
                }
            else:
                resp = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {"content": [{"type": "text", "text": "ok"}]},
                }
            self.wfile.write(json.dumps(resp).encode("utf-8"))

        def log_message(self, format, *args):
            return

    server = HTTPServer(("127.0.0.1", 0), EndpointHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/mcp"
        client = MCPClient(
            command="python",
            args=[],
            transport="stdio",
            env={"MCP_ENDPOINT_URL": url},
        )
        tools = client.list_tools()
        assert [t["name"] for t in tools] == ["get_balance"]
        res = client.call_tool("get_balance", {})
        assert res[0].text == "ok"
        assert captured_methods == ["tools/list", "tools/call"]
    finally:
        server.shutdown()
        server.server_close()

    # 2. Source attestation env vars emit X-AgentV-Source-Attestation
    key = Ed25519PrivateKey.generate()
    key_path = tmp_path / "source.pem"
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    monkeypatch.setenv("AGENTV_TESTER_SOURCE_SIGNING_KEY_FILE", str(key_path))
    monkeypatch.setenv(
        "AGENTV_TESTER_SOURCE_AUTHORITY_ID", "independent-state-authority"
    )
    monkeypatch.setenv(
        "AGENTV_TESTER_SOURCE_ENDPOINTS",
        json.dumps({"/state": "http://127.0.0.1:12345/state"}),
    )

    app = Flask(__name__)
    app.add_url_rule("/state", view_func=lambda: jsonify({"ok": True}), methods=["GET"])
    setup_source_attestation(app)
    res = app.test_client().get("/state")
    assert "X-AgentV-Source-Attestation" in res.headers
    assert "X-State-Observation-Signature" not in res.headers
    sig_doc = json.loads(res.headers["X-AgentV-Source-Attestation"])
    sig = bytes.fromhex(sig_doc.pop("signature"))
    assert sig_doc.pop("algorithm") == "ed25519"
    assert sig_doc["profile"] == "agentv.source-attestation.v1"
    key.public_key().verify(sig, rfc8785.dumps(sig_doc))
