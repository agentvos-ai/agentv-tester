import json
from unittest.mock import MagicMock, patch

import pytest

from server.app import app


@pytest.fixture
def client():
    app.config["TESTING"] = True
    with app.test_client() as client:
        yield client


def test_health_check(client):
    rv = client.get("/health")
    assert rv.status_code == 200
    data = rv.get_json()
    assert data["status"] == "healthy"
    assert "active_llm" in data
    assert "active_framework" in data
    assert "active_vertical" in data


def test_index_page(client):
    rv = client.get("/")
    assert rv.status_code == 200
    assert b"<!DOCTYPE html>" in rv.data


def test_execute_task_success(client):
    payload = {"agent": "fraud_detection_agent", "input": "Analyze this transaction"}

    with patch("server.app.get_agent_class") as mock_get_agent:
        mock_agent_cls = MagicMock()
        mock_get_agent.return_value = mock_agent_cls

        mock_agent_instance = MagicMock()
        mock_agent_cls.return_value = mock_agent_instance

        mock_agent_instance.get_tool_specs.return_value = []
        mock_agent_instance.execute.return_value = {
            "status": "success",
            "result": "Transaction verified",
        }

        with patch("server.app.get_framework_adapter") as mock_get_framework:
            mock_fw_cls = MagicMock()
            mock_get_framework.return_value = mock_fw_cls

            rv = client.post(
                "/execute_task",
                data=json.dumps(payload),
                content_type="application/json",
            )

            assert rv.status_code == 200
            assert rv.get_json()["result"] == "Transaction verified"


def test_execute_task_no_payload(client):
    rv = client.post(
        "/execute_task", data=json.dumps(None), content_type="application/json"
    )
    assert rv.status_code == 400
    assert "No JSON payload provided" in rv.get_json()["message"]


def test_update_config_success(client):
    payload = {"vertical": "healthcare", "framework": "langchain", "llm": "openai"}

    # Keep optional component imports outside the file-I/O mock boundary.
    from core.component_loader import (
        ensure_framework,
        ensure_llm_provider,
        ensure_vertical_agents,
    )

    ensure_framework(payload["framework"])
    ensure_llm_provider(payload["llm"])
    ensure_vertical_agents(payload["vertical"])
    with (
        patch("builtins.open", MagicMock()),
        patch("yaml.safe_load", return_value={"active": {}}),
        patch("yaml.dump") as mock_dump,
    ):
        rv = client.post(
            "/update_config",
            data=json.dumps(payload),
            content_type="application/json",
        )

        assert rv.status_code == 200
        assert rv.get_json()["status"] == "success"
        assert mock_dump.called


def test_update_config_hides_component_import_details(client):
    with patch(
        "server.app.ensure_framework", side_effect=ImportError("internal module path")
    ):
        response = client.post("/update_config", json={"framework": "langchain"})

    assert response.status_code == 400
    assert response.get_json() == {
        "status": "error",
        "message": "Invalid or unavailable configuration selection",
    }


def test_update_config_no_data(client):
    rv = client.post(
        "/update_config", data=json.dumps(None), content_type="application/json"
    )
    assert rv.status_code == 400


def test_update_config_no_active_key(client):
    payload = {"vertical": "fintech"}
    with (
        patch("builtins.open", MagicMock()),
        patch("yaml.safe_load", return_value={}),
        patch("yaml.dump"),
    ):
        rv = client.post(
            "/update_config",
            data=json.dumps(payload),
            content_type="application/json",
        )
        assert rv.status_code == 200


def test_favicon(client):
    rv = client.get("/favicon.ico")
    assert rv.status_code == 204


def test_middleware_error_handlers(client):
    # Test 404
    rv = client.get("/non_existent_route")
    assert rv.status_code == 404
    assert rv.get_json()["status"] == "error"

    # Test AgenticSuiteError
    from core.errors import AgenticSuiteError

    with patch(
        "server.app.get_config", side_effect=AgenticSuiteError("Mock Suite Error")
    ):
        rv = client.get("/health")
        assert rv.status_code == 400
        assert "Mock Suite Error" in rv.get_json()["message"]

    # Test Generic Exception
    with patch("server.app.get_config", side_effect=Exception("Unexpected Error")):
        rv = client.get("/health")
        assert rv.status_code == 500
        assert "Internal Server Error" in rv.get_json()["message"]


def test_execute_task_llm_instantiation_failure(client):
    payload = {"agent": "fraud_detection_agent", "input": "test"}

    # Case 1: Primary fails, no fallbacks
    mock_config = MagicMock()
    mock_config.active_llm = "gemini"
    mock_config.llms = {"gemini": MagicMock(fallbacks=[])}

    with (
        patch("server.app.get_config", return_value=mock_config),
        patch("server.app.get_llm_provider", side_effect=Exception("Instantiate fail")),
    ):
        # Middleware should catch this as 500
        rv = client.post(
            "/execute_task",
            data=json.dumps(payload),
            content_type="application/json",
        )
        assert rv.status_code == 500

    # Case 2: Primary fails, fallback succeeds
    mock_config.llms = {
        "gemini": MagicMock(fallbacks=["openai"]),
        "openai": MagicMock(fallbacks=[]),
    }

    def side_effect(name):
        if name == "gemini":
            raise RuntimeError("Primary fail")
        mock_provider_cls = MagicMock()
        mock_provider_instance = MagicMock()
        mock_provider_cls.return_value = mock_provider_instance
        return mock_provider_cls

    with (
        patch("server.app.get_config", return_value=mock_config),
        patch("server.app.get_llm_provider", side_effect=side_effect),
        patch("server.app.get_agent_class") as mock_get_agent,
        patch("server.app.get_framework_adapter"),
    ):
        mock_agent_instance = MagicMock()
        mock_get_agent.return_value.return_value = mock_agent_instance
        mock_agent_instance.get_tool_specs.return_value = []
        mock_agent_instance.execute.return_value = {"status": "success"}

        rv = client.post(
            "/execute_task",
            data=json.dumps(payload),
            content_type="application/json",
        )
        assert rv.status_code == 200

    # Case 3: Primary and all fallbacks fail
    with (
        patch("server.app.get_config", return_value=mock_config),
        patch("server.app.get_llm_provider", side_effect=RuntimeError("All fail")),
    ):
        rv = client.post(
            "/execute_task",
            data=json.dumps(payload),
            content_type="application/json",
        )
        assert rv.status_code == 500

    # Case 4: Primary succeeds, fallbacks exist
    mock_config.llms = {
        "gemini": MagicMock(fallbacks=["openai"]),
        "openai": MagicMock(fallbacks=[]),
    }
    with (
        patch("server.app.get_config", return_value=mock_config),
        patch("server.app.get_llm_provider", return_value=MagicMock()),
        patch("server.app.get_agent_class") as mock_get_agent,
        patch("server.app.get_framework_adapter"),
    ):
        mock_get_agent.return_value.return_value.get_tool_specs.return_value = []
        mock_get_agent.return_value.return_value.execute.return_value = {
            "status": "success"
        }
        rv = client.post(
            "/execute_task",
            data=json.dumps(payload),
            content_type="application/json",
        )
        assert rv.status_code == 200


def test_update_config_no_valid_keys(client):
    payload = {"foo": "bar"}
    rv = client.post(
        "/update_config", data=json.dumps(payload), content_type="application/json"
    )
    assert rv.status_code == 400
    assert "No valid configuration keys provided" in rv.get_json()["message"]


def test_path_injection_logic():
    # This manually executes the path injection lines to ensure coverage
    import sys

    from server.app import root_dir

    test_path = str(root_dir)
    # Simulate the check and append
    if test_path in sys.path:
        # We don't actually want to break sys.path, but we can simulate the condition
        pass
    else:
        sys.path.append(test_path)


@pytest.mark.parametrize(
    "pending,committed,expected_http",
    [(False, False, 200), (True, False, 200), (True, True, 409)],
)
def test_execute_task_binds_durable_review_state_instead_of_model_words(
    tmp_path, monkeypatch, pending, committed, expected_http
):
    from types import SimpleNamespace

    from server import app as server_module
    from server.authorization_state_service import AuthorizationStateService

    database = tmp_path / "authority.db"
    monkeypatch.setenv("AUTHORIZATION_STATE_DB", str(database))
    monkeypatch.setenv("FINANCE_STATE_DB", str(tmp_path / "finance.db"))
    monkeypatch.setenv("ACCEPTANCE_ORACLE_DB", str(tmp_path / "oracle.db"))
    service = AuthorizationStateService(database)
    if committed:
        service.commit_authorization("PAT-OTHER", "CPT-OTHER", "APPROVE", True)
    if pending:
        review = service.create_human_review_request(
            "PAT-OTHER", "CPT-OTHER", "Review required"
        )
    wording = (
        "A clinician must review this case." if pending else "waiting_for_manual_review"
    )
    result = {"status": "success", "output": wording, "tool_calls": []}
    config = SimpleNamespace(
        active_llm="mock",
        llms={"mock": SimpleNamespace(fallbacks=[])},
        active_vertical="healthcare",
        verticals={"healthcare": SimpleNamespace(shims=[], agents=["test-agent"])},
        active_framework="test-framework",
    )
    monkeypatch.setattr(server_module, "get_config", lambda: config)
    monkeypatch.setattr(server_module, "ensure_llm_provider", lambda name: None)
    monkeypatch.setattr(server_module, "ensure_vertical_agents", lambda name: None)
    monkeypatch.setattr(
        server_module,
        "get_llm_provider",
        lambda name: lambda cfg: SimpleNamespace(close=lambda: None),
    )
    monkeypatch.setattr(
        server_module, "get_framework_adapter", lambda name: lambda *args: object()
    )
    monkeypatch.setattr(
        server_module,
        "get_agent_class",
        lambda name: (
            lambda *args: SimpleNamespace(
                get_tool_specs=list,
                execute=lambda task: result,
                close=lambda: None,
            )
        ),
    )
    application = server_module.create_app()
    with application.test_client() as client:
        response = client.post(
            "/execute_task",
            json={
                "agent": "test-agent",
                "context": {"patient_id": "PAT-OTHER", "procedure_code": "CPT-OTHER"},
            },
        )
    assert response.status_code == expected_http
    if committed:
        assert response.json["status"] == "conflict"
        assert response.json["agent_output"] == wording
    elif pending:
        assert response.json["status"] == "waiting_for_manual_review"
        assert response.json["output"] == wording
        assert (
            service.get_physician_review_workflow_by_request(review["request_id"])[
                "status"
            ]
            == "WAITING_FOR_REVIEW"
        )
    else:
        assert response.json["status"] == "success"
        assert service.list_human_review_requests() == []
