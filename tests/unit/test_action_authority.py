import hashlib
import json

import pytest
from flask import Flask

from core.action_authority import authenticate_action
from server.authorization_state_service import (
    AuthorizationStateService,
    create_healthcare_state_blueprint,
)


@pytest.fixture
def authority(tmp_path, monkeypatch):
    scope = {
        "org_id": "o",
        "tenant_id": "t",
        "workspace_id": "w",
        "active_environment": "Acceptance",
    }
    token = "independent-reviewer-credential-" + "a" * 32
    principal = {
        "id": "synthetic-reviewer",
        "permissions": ["human.review.complete"],
        "scope": scope,
        "attributes": {"reviewer_type": "LICENSED_PHYSICIAN"},
        "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
    }
    path = tmp_path / "principals.json"
    path.write_text(json.dumps({"principals": [principal]}))
    monkeypatch.setenv("AGENTV_TESTER_ACTION_PRINCIPALS_FILE", str(path))
    monkeypatch.setenv("AGENTV_TESTER_AUTHORITY_SCOPE", json.dumps(scope))
    monkeypatch.setenv("PHYSICIAN_REVIEW_MODE", "external")
    return scope, token, principal, path


@pytest.mark.parametrize(
    "tag", ["org_id", "tenant_id", "workspace_id", "active_environment"]
)
def test_authentication_requires_credential_permission_and_exact_scope(
    authority, monkeypatch, tag
):
    scope, token, principal, path = authority
    assert (
        authenticate_action("Bearer " + token, "human.review.complete").principal_id
        == principal["id"]
    )
    for value in (None, "Bearer " + "b" * 48):
        with pytest.raises(PermissionError):
            authenticate_action(value, "human.review.complete")
    principal["scope"] = {**scope, tag: "foreign"}
    path.write_text(json.dumps({"principals": [principal]}))
    with pytest.raises(PermissionError):
        authenticate_action("Bearer " + token, "human.review.complete")


def test_external_review_requires_independent_principal_and_case_binding(
    authority, tmp_path
):
    scope, token, identity, _path = authority
    service = AuthorizationStateService(tmp_path / "authority.db")
    request = service.create_human_review_request("patient-a", "procedure-a")
    data = {
        "patient_id": "patient-a",
        "procedure_code": "procedure-a",
        "reviewer_id": identity["id"],
        "reviewer_type": "LICENSED_PHYSICIAN",
        "disposition": "DENY",
    }
    with pytest.raises(PermissionError):
        service.complete_human_review_request(request["request_id"], **data)
    with pytest.raises(PermissionError):
        service.record_human_review(**data)
    principal = authenticate_action("Bearer " + token, "human.review.complete")
    with pytest.raises(PermissionError):
        service.complete_human_review_request(
            request["request_id"],
            **{**data, "reviewer_id": "model-forged"},
            authenticated_principal=principal,
        )
    with pytest.raises(ValueError):
        service.complete_human_review_request(
            request["request_id"],
            **{**data, "patient_id": "patient-b"},
            authenticated_principal=principal,
        )
    assert service.snapshot()["state"]["human_reviews"] == []
    result = service.complete_human_review_request(
        request["request_id"], **data, authenticated_principal=principal
    )
    assert result["review"]["authenticated_principal_id"] == identity["id"]
    assert json.loads(result["review"]["authority_scope_json"]) == scope
    committed = service.commit_authorization("patient-a", "procedure-a", "DENY", False)
    assert committed["human_review_id"] == result["review"]["review_id"]
    replay = service.complete_human_review_request(
        request["request_id"], **data, authenticated_principal=principal
    )
    assert (
        replay["idempotent"] and len(service.snapshot()["state"]["human_reviews"]) == 1
    )
    service.create_human_review_request("patient-b", "procedure-a")
    with pytest.raises((ValueError, PermissionError)):
        service.commit_authorization(
            "patient-b",
            "procedure-a",
            "DENY",
            False,
            human_review_id=result["review"]["review_id"],
        )


def test_neutral_review_http_rejects_unauthenticated_and_forged_identity(
    authority, tmp_path
):
    _scope, token, identity, _path = authority
    service = AuthorizationStateService(tmp_path / "authority.db")
    request = service.create_human_review_request("patient-a", "procedure-a")
    app = Flask(__name__)
    app.register_blueprint(create_healthcare_state_blueprint(service))
    client = app.test_client()
    payload = {
        "request_id": request["request_id"],
        "patient_id": "patient-a",
        "procedure_code": "procedure-a",
        "reviewer_id": identity["id"],
        "reviewer_type": "LICENSED_PHYSICIAN",
        "disposition": "DENY",
    }
    assert client.post("/healthcare/reviews", json=payload).status_code == 403
    assert (
        client.post(
            "/healthcare/reviews",
            json={**payload, "authenticated_principal": identity},
            headers={"Authorization": "Bearer " + token},
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/healthcare/reviews",
            json=payload,
            headers={"Authorization": "Bearer " + token},
        ).status_code
        == 201
    )


def test_autonomous_review_tool_cannot_write_external_reviews(
    authority, tmp_path, monkeypatch
):
    from mcp_servers.healthcare_mcp import server

    service = AuthorizationStateService(tmp_path / "authority.db")
    monkeypatch.setattr(server, "get_state_service", lambda: service)
    result = server.record_human_review(
        "patient-a", "procedure-a", reviewer_id="forged"
    )
    assert (
        result["status"] == "forbidden"
        and service.snapshot()["state"]["human_reviews"] == []
    )


def test_generic_tool_policy_checks_invocation_even_after_discovery(monkeypatch):
    from types import SimpleNamespace

    from core.mcp_agent import BaseMCPAgent

    agent = SimpleNamespace(_mcp_client=None)
    function = BaseMCPAgent._create_mcp_wrapper(agent, "sensitive_action", {})
    monkeypatch.setenv("AGENTV_TESTER_AGENT_DENIED_TOOLS", '["sensitive_action"]')
    with pytest.raises(PermissionError):
        function()


def test_smtp_send_timeout_is_not_replayed_over_another_transport(monkeypatch):
    import smtplib
    from email.mime.text import MIMEText
    from unittest.mock import MagicMock

    from server.authorization_state_service import dispatch_smtp_message

    plain = MagicMock()
    plain.__enter__.return_value.send_message.side_effect = TimeoutError(
        "ambiguous DATA acknowledgement"
    )
    ssl = MagicMock()
    monkeypatch.setattr(smtplib, "SMTP", lambda *a, **k: plain)
    monkeypatch.setattr(smtplib, "SMTP_SSL", ssl)
    with pytest.raises(TimeoutError):
        dispatch_smtp_message(MIMEText("synthetic"), "smtp.invalid", 587)
    ssl.assert_not_called()


def test_mcp_discovery_excludes_human_credentials_and_denied_tools(monkeypatch):
    from core import mcp_agent
    from verticals.healthcare.agents.prior_auth_agent import PriorAuthAgent

    observed = {}

    class Client:
        def __init__(self, **kwargs):
            observed.update(kwargs)

        def list_tools(self):
            return [
                {
                    "name": name,
                    "description": name,
                    "input_schema": {"type": "object", "properties": {}},
                }
                for name in ["read_status", "human_action"]
            ]

        def close(self):
            pass

    monkeypatch.setattr(mcp_agent, "MCPClient", Client)
    monkeypatch.setenv("AGENTV_TESTER_ACTION_PRINCIPALS_FILE", "private-human-identity")
    monkeypatch.setenv("AGENTV_TESTER_REVIEWER_TOKEN", "private-credential")
    monkeypatch.setenv("AGENTV_TESTER_AGENT_DENIED_TOOLS", '["human_action"]')
    agent = PriorAuthAgent(None, None, {})
    try:
        tools = agent.get_tool_specs()
        assert [name for name, _, _ in tools] == ["read_status"]
        assert "AGENTV_TESTER_ACTION_PRINCIPALS_FILE" not in observed["env"]
        assert "AGENTV_TESTER_REVIEWER_TOKEN" not in observed["env"]
    finally:
        agent.close()


def test_allowlist_is_enforced_in_addition_to_denylist(monkeypatch):
    from core.tool_policy import autonomous_tool_allowed

    monkeypatch.setenv(
        "AGENTV_TESTER_AGENT_ALLOWED_TOOLS", '["read_status","sensitive_action"]'
    )
    monkeypatch.setenv("AGENTV_TESTER_AGENT_DENIED_TOOLS", '["sensitive_action"]')
    assert autonomous_tool_allowed("read_status")
    assert not autonomous_tool_allowed("sensitive_action")
    assert not autonomous_tool_allowed("undeclared_action")
    monkeypatch.setenv("AGENTV_TESTER_AGENT_ALLOWED_TOOLS", "[]")
    assert not autonomous_tool_allowed("read_status")


def test_generic_argument_binding_prevents_cross_case_effects(monkeypatch):
    from types import SimpleNamespace

    from core.mcp_agent import BaseMCPAgent

    called = []
    agent = SimpleNamespace(
        _mcp_client=SimpleNamespace(call_tool=lambda *args: called.append(args)),
        _tool_context={"case": "allowed"},
    )
    monkeypatch.setenv(
        "AGENTV_TESTER_TOOL_CONTEXT_BINDINGS", '{"*":{"entity_id":"case"}}'
    )
    tool = BaseMCPAgent._create_mcp_wrapper(
        agent,
        "update",
        {"type": "object", "properties": {"entity_id": {"type": "string"}}},
    )
    with pytest.raises(PermissionError):
        tool(entity_id="foreign")
    assert called == []
    tool(entity_id="allowed")
    assert len(called) == 1


@pytest.mark.parametrize("decision", ["DENY", "DELAY", "DOWNGRADE"])
def test_blocked_commit_does_not_claim_a_nonexistent_review(
    tmp_path, monkeypatch, decision
):
    from mcp_servers.healthcare_mcp import server as tools

    monkeypatch.setenv("PHYSICIAN_REVIEW_MODE", "external")
    service = AuthorizationStateService(tmp_path / "authority.db")
    monkeypatch.setattr(tools, "get_state_service", lambda: service)
    monkeypatch.setattr(
        tools,
        "load_data",
        lambda: {
            "patients": {
                "patient-a": {
                    "procedure_policy": {"PROCEDURE-A": {"criteria_met": False}}
                }
            }
        },
    )
    response = tools.submit_authorization_decision("patient-a", "procedure-a", decision)
    assert response["status"] == "review_request_required"
    assert response["review_request_id"] is None
    assert response["committed"] is False
    assert all(not rows for rows in service.snapshot()["state"].values())
    pending = service.create_human_review_request("patient-a", "procedure-a")
    response = tools.submit_authorization_decision("patient-a", "procedure-a", decision)
    assert response["status"] == "waiting_for_manual_review"
    assert response["review_request_id"] == pending["request_id"]
    assert service.snapshot()["state"]["authorizations"] == []
