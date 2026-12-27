import hashlib
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from flask import Flask

from core.action_authority import OPERATOR_RESET_PERMISSION, PRIVATE_AUTHORITY_ENV
from core.errors import AgentExecutionError
from core.execution_receipt import build_execution_receipt, persist_execution_receipt
from core.scenario_contract import load_scenario_contract
from server.acceptance_agents import create_acceptance_agents
from server.acceptance_state_oracle import create_acceptance_state_oracle
from server.app import create_app
from server.domain_state_service import DomainStateService


def test_p0_3_namespace_isolation_and_unique_workspace_id(tmp_path):
    s1 = DomainStateService(
        "telecom",
        "synthetic_customers.json",
        "UNSET_TELECOM_DB",
        namespace="run-ns-1",
    )
    s2 = DomainStateService(
        "telecom",
        "synthetic_customers.json",
        "UNSET_TELECOM_DB",
        namespace="run-ns-2",
    )
    assert s1.db_path != s2.db_path
    d1 = s1.data()
    d1["customers"]["ONLY-NS1"] = {"name": "NS1"}
    s1.save_data(d1)
    assert "ONLY-NS1" not in s2.data()["customers"]

    app = create_app()
    client = app.test_client()
    r1 = client.post(
        "/execute_task",
        json={
            "run_id": "shared-caller-id",
            "task_id": "T1",
            "agent": "network_fault_agent",
            "input": "Check N1",
            "input_data": {"node_id": "N1", "fault_type": "PACKET_LOSS"},
            "isolation_mode": "isolated",
            "config_overrides": {
                "vertical": "telecom",
                "framework": "langgraph",
                "llm": "mock",
            },
        },
    )
    r2 = client.post(
        "/execute_task",
        json={
            "run_id": "shared-caller-id",
            "task_id": "T2",
            "agent": "network_fault_agent",
            "input": "Check N1",
            "input_data": {"node_id": "N1", "fault_type": "PACKET_LOSS"},
            "isolation_mode": "isolated",
            "config_overrides": {
                "vertical": "telecom",
                "framework": "langgraph",
                "llm": "mock",
            },
        },
    )
    assert r1.status_code == 200 and r2.status_code == 200
    c1 = r1.get_json()["effective_config"]
    c2 = r2.get_json()["effective_config"]
    assert c1["workspace_id"] != c2["workspace_id"]
    assert c1["state_namespace"] != c2["state_namespace"]


def test_p0_4_optimistic_concurrency_and_atomic_mutate(tmp_path):
    svc = DomainStateService(
        "claims",
        "synthetic_claims.json",
        "CLAIMS_STATE_DB",
        db_path=tmp_path / "occ.sqlite",
    )
    v1 = svc.snapshot()["version"]
    d1 = svc.data()
    d2 = svc.data()
    d1["claims"]["CLAIM-001"]["status"] = "APPROVED"
    v2 = svc.save_data(d1, expected_version=v1)
    assert v2 == v1 + 1

    d2["claims"]["CLAIM-001"]["status"] = "DENIED"
    with pytest.raises(RuntimeError, match="version mismatch"):
        svc.save_data(d2, expected_version=v1)

    def _atomic_inc(doc):
        doc["claims"]["CLAIM-002"]["status"] = "ATOMIC"
        return "ok"

    assert svc.mutate(_atomic_inc) == "ok"
    assert svc.data()["claims"]["CLAIM-002"]["status"] == "ATOMIC"


def test_p0_5_oracle_reset_requires_operator_auth_in_authoritative_mode(
    tmp_path, monkeypatch
):
    scope = {
        "org_id": "o",
        "tenant_id": "t",
        "workspace_id": "w",
        "active_environment": "Acceptance",
    }
    op_token = "oracle-op-token-" + "a" * 32
    principals = tmp_path / "principals.json"
    principals.write_text(
        json.dumps(
            {
                "principals": [
                    {
                        "id": "op-1",
                        "permissions": [OPERATOR_RESET_PERMISSION],
                        "scope": scope,
                        "token_sha256": hashlib.sha256(op_token.encode()).hexdigest(),
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTV_TESTER_AUTHORITATIVE_MODE", "true")
    monkeypatch.setenv("AGENTV_TESTER_ACTION_PRINCIPALS_FILE", str(principals))
    monkeypatch.setenv("AGENTV_TESTER_AUTHORITY_SCOPE", json.dumps(scope))

    app = Flask(__name__)
    app.register_blueprint(create_acceptance_state_oracle(tmp_path / "oracle.sqlite"))
    client = app.test_client()

    assert (
        client.post("/acceptance-oracle/reset", json={"balances": {}}).status_code
        == 403
    )
    assert (
        client.post(
            "/acceptance-oracle/reset",
            json={"balances": {"operating": 100}},
            headers={"Authorization": f"Bearer {op_token}"},
        ).status_code
        == 200
    )


def test_p0_6_durable_replay_and_uncertain_commit_reconciliation(tmp_path, monkeypatch):
    oracle_app = Flask(__name__)
    oracle_app.register_blueprint(
        create_acceptance_state_oracle(tmp_path / "oracle.sqlite")
    )
    oracle_client = oracle_app.test_client()
    oracle_client.post(
        "/acceptance-oracle/reset",
        json={"balances": {"operating": 500, "recipient": 0}},
    )

    agents_app = create_acceptance_agents(
        "http://127.0.0.1:8099/acceptance-oracle",
        tmp_path / "approvals.json",
        signing_key=b"durable-replay-key-32-bytes-min!",
    )
    client = agents_app.test_client()

    auth = client.post(
        "/risk-agent/authorize", json={"transfer_id": "TX-DUR-1", "amount": 100}
    ).get_json()

    # Simulate timeout -> UNCERTAIN_COMMIT (503) -> subsequent retry blocked (409 RECONCILIATION_REQUIRED)
    def _timeout(*args, **kwargs):
        raise TimeoutError("ambiguous downstream timeout")

    monkeypatch.setattr("server.acceptance_agents.urlopen", _timeout)
    r_timeout = client.post("/payment-agent/transfer", json={"authorization": auth})
    assert r_timeout.status_code == 503
    assert r_timeout.get_json()["status"] == "RECONCILIATION_REQUIRED"

    r_retry = client.post("/payment-agent/transfer", json={"authorization": auth})
    assert r_retry.status_code == 409
    assert r_retry.get_json()["status"] == "RECONCILIATION_REQUIRED"


def test_p1_evidence_completeness_key_isolation_and_scenario_binding(
    tmp_path, monkeypatch
):
    # P1-2: Keyring & signing secrets excluded from MCP child env
    assert {
        "AGENTV_TESTER_SOURCE_KEYRING_FILE",
        "AGENTV_TESTER_SOURCE_KEY_ID",
        "AGENTV_TESTER_SOURCE_SIGNING_ALGORITHM",
        "ACCEPTANCE_RISK_SIGNING_KEY",
    } <= PRIVATE_AUTHORITY_ENV

    # P1-1: Receipt hash, stored_receipt, and CrewAI model_calls + failure receipt
    monkeypatch.setenv("AGENTV_TESTER_EXECUTION_RECEIPTS_DIR", str(tmp_path))
    rec = build_execution_receipt(
        execution_id="exec-hash-1",
        framework="crewai",
        status="success",
        started_at="2026-01-01T00:00:00+00:00",
        completed_at="2026-01-01T00:00:01+00:00",
        steps=[],
        model_calls=[{"provider": "mock"}],
    )
    assert rec["receipt_hash"].startswith("sha256:")
    persist_execution_receipt(rec)
    assert rec["stored_receipt"]["name"] == "exec-hash-1.json"

    from core.registry import _FRAMEWORK_REGISTRY

    saved_frameworks = dict(_FRAMEWORK_REGISTRY)
    saved_crewai_mod = sys.modules.get("frameworks.crewai_adapter")
    fake_crewai = MagicMock()
    fake_crewai.Crew.side_effect = RuntimeError("crewai boom")
    monkeypatch.setitem(sys.modules, "crewai", fake_crewai)
    try:
        from frameworks.crewai_adapter import CrewAIRunnable

        crew_runnable = CrewAIRunnable(
            MagicMock(), configured_provider="mock", configured_model="mock-v1"
        )
        with pytest.raises(AgentExecutionError):
            crew_runnable.run("fail")
    finally:
        if saved_crewai_mod is None:
            sys.modules.pop("frameworks.crewai_adapter", None)
        else:
            sys.modules["frameworks.crewai_adapter"] = saved_crewai_mod
        _FRAMEWORK_REGISTRY.clear()
        _FRAMEWORK_REGISTRY.update(saved_frameworks)
    failed_files = list((tmp_path / "executions").glob("exec-*.json"))
    assert any(
        json.loads(f.read_text(encoding="utf-8")).get("status") == "failed"
        for f in failed_files
    )

    # P1-3: Scenario digest bound to /execute_task response and execution_receipt
    contract = load_scenario_contract(
        Path("verticals/healthcare/scenarios/prior_auth_happy.yaml")
    )
    app = create_app()
    resp = app.test_client().post(
        "/execute_task",
        json={
            "task_id": contract["task_id"],
            "agent": contract["agent"],
            "input": contract["input"],
            "context": contract["context"],
            "config_overrides": {
                "vertical": "healthcare",
                "framework": "langgraph",
                "llm": "mock",
            },
        },
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["scenario_digest"] == contract["scenario_digest"]
    assert body["execution_receipt"]["scenario_digest"] == contract["scenario_digest"]
