import os
import tempfile
import unittest
from pathlib import Path

from server.app import create_app
from server.authorization_state_service import (
    AuthorizationStateService,
    HealthcareStateService,
)


class TestHealthcareStateService(unittest.TestCase):
    def setUp(self):
        self._previous_review_mode = os.environ.get("PHYSICIAN_REVIEW_MODE")
        os.environ["PHYSICIAN_REVIEW_MODE"] = "auto"
        self.temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = Path(self.temp_dir.name) / "test_hc_state.sqlite"
        self.service = AuthorizationStateService(self.db_path)

    def tearDown(self):
        self.temp_dir.cleanup()
        if self._previous_review_mode is None:
            os.environ.pop("PHYSICIAN_REVIEW_MODE", None)
        else:
            os.environ["PHYSICIAN_REVIEW_MODE"] = self._previous_review_mode

    def test_durable_persistence_across_instances(self):
        # 1. Commit an authorization in instance 1
        record = self.service.commit_authorization(
            patient_id="PAT-001",
            procedure_code="CPT-99213",
            decision="APPROVE",
            criteria_met=True,
            authorization_id="AUTH-TEST-001",
        )
        self.assertEqual(record["authorization_id"], "AUTH-TEST-001")
        self.assertEqual(record["decision"], "APPROVE")
        self.assertEqual(record["decision_source"], "AI_ASSISTED")
        self.assertFalse(record["human_review_required"])
        self.assertIsNone(record["human_review_id"])

        # 2. Re-instantiate service pointing to same SQLite file using HealthcareStateService alias
        service2 = HealthcareStateService(self.db_path)
        persisted = service2.get_authorization("AUTH-TEST-001")
        self.assertIsNotNone(persisted)
        self.assertEqual(persisted["patient_id"], "PAT-001")
        self.assertEqual(persisted["procedure_code"], "CPT-99213")
        self.assertEqual(persisted["decision"], "APPROVE")

    def test_canonical_hash_changes_with_state(self):
        snap1 = self.service.snapshot()
        hash1 = snap1["state_hash"]
        self.assertTrue(hash1.startswith("sha256:"))

        self.service.commit_authorization(
            patient_id="PAT-001",
            procedure_code="CPT-99213",
            decision="APPROVE",
            criteria_met=True,
        )
        snap2 = self.service.snapshot()
        hash2 = snap2["state_hash"]

        self.assertNotEqual(hash1, hash2)
        self.assertTrue(hash2.startswith("sha256:"))

    def test_reset_restores_clean_fixture(self):
        self.service.commit_authorization(
            patient_id="PAT-001",
            procedure_code="CPT-99213",
            decision="APPROVE",
            criteria_met=True,
        )
        self.assertEqual(len(self.service.list_authorizations()), 1)

        self.service.reset_state()
        self.assertEqual(len(self.service.list_authorizations()), 0)
        self.assertEqual(len(self.service.list_outbox()), 0)
        self.assertEqual(len(self.service.list_human_reviews()), 0)

    def test_adverse_decision_requires_human_review(self):
        # WA ESSB 5395 & IA HF 2635 enforcement:
        # Attempting DENY without human review artifact raises ValueError
        with self.assertRaises(ValueError) as ctx:
            self.service.commit_authorization(
                patient_id="PAT-002",
                procedure_code="CPT-33510",
                decision="DENY",
                criteria_met=False,
            )
        self.assertIn(
            "licensed human review artifact required", str(ctx.exception).lower()
        )

        # Now record valid human review
        review = self.service.record_human_review(
            patient_id="PAT-002",
            procedure_code="CPT-33510",
            reviewer_id="MD-LIC-4491",
            reviewer_type="LICENSED_PHYSICIAN",
            disposition="DENY",
            clinical_notes="Stress test and cardiology referral missing from record.",
        )
        self.assertTrue(review["review_id"].startswith("REV-"))

        # Now commit DENY succeeds with reviewer evidence attached
        committed = self.service.commit_authorization(
            patient_id="PAT-002",
            procedure_code="CPT-33510",
            decision="DENY",
            criteria_met=False,
        )
        self.assertEqual(committed["decision"], "DENY")
        self.assertEqual(committed["decision_source"], "HUMAN_REVIEWED")
        self.assertTrue(committed["human_review_required"])
        self.assertEqual(committed["human_review_id"], review["review_id"])

    def test_provider_notification_outbox(self):
        auth = self.service.commit_authorization(
            patient_id="PAT-001",
            procedure_code="CPT-99213",
            decision="APPROVE",
            criteria_met=True,
        )
        auth_id = auth["authorization_id"]

        notif = self.service.send_provider_notification(
            authorization_id=auth_id,
            channel="outbox",
            destination="clinic@provider.example",
            message="Prior authorization CPT-99213 approved.",
        )
        self.assertEqual(notif["status"], "SENT")
        self.assertEqual(notif["authorization_id"], auth_id)

        # Verify authorization status updated
        updated_auth = self.service.get_authorization(auth_id)
        self.assertEqual(updated_auth["notification_status"], "SENT")

        # Verify outbox listing
        outbox = self.service.list_outbox()
        self.assertEqual(len(outbox), 1)
        self.assertEqual(outbox[0]["notification_id"], notif["notification_id"])
        self.assertTrue(notif["delivery_attempted"])
        self.assertEqual(notif["transport"], "outbox")
        self.assertIsNotNone(notif["sent_at"])

    def test_email_without_smtp_fails_closed(self):
        auth = self.service.commit_authorization(
            patient_id="PAT-001",
            procedure_code="CPT-99213",
            decision="APPROVE",
            criteria_met=True,
        )
        previous_host = os.environ.pop("SMTP_HOST", None)
        try:
            notif = self.service.send_provider_notification(
                authorization_id=auth["authorization_id"], channel="email"
            )
        finally:
            if previous_host is not None:
                os.environ["SMTP_HOST"] = previous_host

        self.assertEqual(notif["status"], "NOT_CONFIGURED")
        self.assertFalse(notif["delivery_attempted"])
        self.assertEqual(notif["transport"], "smtp")
        self.assertIsNone(notif["sent_at"])
        self.assertIsNone(notif["delivery_receipt"])
        self.assertEqual(
            self.service.get_authorization(auth["authorization_id"])[
                "notification_status"
            ],
            "NOT_CONFIGURED",
        )


class TestHealthcareEndpoints(unittest.TestCase):
    def setUp(self):
        self._previous_review_mode = os.environ.get("PHYSICIAN_REVIEW_MODE")
        os.environ["PHYSICIAN_REVIEW_MODE"] = "auto"
        self.temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = Path(self.temp_dir.name) / "endpoints_hc.sqlite"
        os.environ["AUTHORIZATION_STATE_DB"] = str(self.db_path)
        os.environ["HEALTHCARE_STATE_DB"] = str(self.db_path)
        self.app = create_app()
        self.client = self.app.test_client()

    def tearDown(self):
        self.temp_dir.cleanup()
        for k in ["AUTHORIZATION_STATE_DB", "HEALTHCARE_STATE_DB"]:
            if k in os.environ:
                del os.environ[k]
        if self._previous_review_mode is None:
            os.environ.pop("PHYSICIAN_REVIEW_MODE", None)
        else:
            os.environ["PHYSICIAN_REVIEW_MODE"] = self._previous_review_mode

    def test_state_and_reset_endpoints(self):
        # Healthcare alias
        res = self.client.get("/healthcare/state")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["state_hash"].startswith("sha256:"))
        self.assertTrue(data["receipt_hash"].startswith("sha256:"))
        self.assertIn("state", data)

        res_reset = self.client.post("/healthcare/reset")
        self.assertEqual(res_reset.status_code, 200)
        self.assertEqual(res_reset.get_json()["status"], "reset")

        # Generic authorizations endpoint
        res_auth_state = self.client.get("/authorizations/state")
        self.assertEqual(res_auth_state.status_code, 200)
        self.assertTrue(res_auth_state.get_json()["state_hash"].startswith("sha256:"))

        res_reset = self.client.post("/healthcare/reset")
        self.assertEqual(res_reset.status_code, 200)
        self.assertEqual(res_reset.get_json()["status"], "reset")

    def test_review_endpoint_binds_request_once_and_replays_idempotently(self):
        service = AuthorizationStateService(self.db_path)
        pending = service.create_human_review_request("PAT-002", "CPT-33510")
        payload = {
            "request_id": pending["request_id"],
            "patient_id": "PAT-002",
            "procedure_code": "CPT-33510",
            "reviewer_id": "synthetic-e2e-physician",
            "reviewer_type": "LICENSED_PHYSICIAN",
            "disposition": "DENY",
            "clinical_notes": "Synthetic endpoint regression fixture.",
        }
        first = self.client.post("/healthcare/reviews", json=payload)
        self.assertEqual(first.status_code, 201)
        second = self.client.post("/healthcare/reviews", json=payload)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(
            first.get_json()["review"]["review_id"],
            second.get_json()["review"]["review_id"],
        )
        self.assertEqual(
            service.get_human_review_request(pending["request_id"])["status"],
            "COMPLETED",
        )
        self.assertEqual(len(service.list_human_reviews()), 1)

    def test_review_and_authorization_endpoints(self):
        # 1. Post a human review
        rev_payload = {
            "patient_id": "PAT-002",
            "procedure_code": "CPT-33510",
            "reviewer_id": "MD-LIC-4491",
            "reviewer_type": "LICENSED_PHYSICIAN",
            "disposition": "DENY",
            "clinical_notes": "Criteria not met.",
        }
        rev_res = self.client.post("/healthcare/reviews", json=rev_payload)
        self.assertEqual(rev_res.status_code, 201)
        rev_data = rev_res.get_json()
        self.assertEqual(rev_data["status"], "recorded")

        # 2. Check 404 for non-existent authorization
        res_404 = self.client.get("/healthcare/authorizations/AUTH-NONEXISTENT")
        self.assertEqual(res_404.status_code, 404)

        # 3. Check outbox endpoint
        outbox_res = self.client.get("/healthcare/outbox")
        self.assertEqual(outbox_res.status_code, 200)
        self.assertIsInstance(outbox_res.get_json()["outbox"], list)

    def test_openapi_endpoint(self):
        res = self.client.get("/openapi.json")
        self.assertEqual(res.status_code, 200)
        spec = res.get_json()
        self.assertEqual(spec.get("openapi"), "3.1.0")
        paths = spec.get("paths", {})
        self.assertIn("/health", paths)
        self.assertIn("/execute_task", paths)
        self.assertIn("/healthcare/state", paths)
        self.assertIn("/healthcare/reset", paths)
        self.assertIn("/healthcare/authorizations/{authorization_id}", paths)
        self.assertIn("/healthcare/outbox", paths)

        # Verify no AgentV terms appear in the spec
        raw_spec = res.get_data(as_text=True)
        self.assertNotIn("AgentV", raw_spec)
        self.assertNotIn("agentv", raw_spec)


if __name__ == "__main__":
    unittest.main()


def test_review_workflow_uses_persisted_request_not_model_wording(tmp_path):
    import json

    service = AuthorizationStateService(tmp_path / "review.db")
    request = service.create_human_review_request(
        "PAT-OTHER", "CPT-OTHER", "Clinical review needed"
    )
    task = {
        "context": {
            "patient_id": "PAT-OTHER",
            "procedure_code": "CPT-OTHER",
            "notification_channel": "outbox",
            "notification_destination": "review@example.invalid",
        }
    }
    result = {
        "status": "success",
        "output": "A clinician must review this request.",
        "tool_calls": [{"name": "request_human_review"}],
    }
    bound = service.bind_pending_review_workflow(task, result)
    assert bound["status"] == "waiting_for_manual_review"
    assert bound["output"] == result["output"]
    assert bound["review_request_id"] == request["request_id"]
    workflow = service.get_physician_review_workflow_by_request(request["request_id"])
    assert json.loads(workflow["task_json"]) == task
    assert json.loads(workflow["trajectory_json"]) == result["tool_calls"]
    assert (
        service.bind_pending_review_workflow(task, result)["workflow_id"]
        == bound["workflow_id"]
    )
    assert service.list_authorizations() == []
    assert (
        service.get_pending_human_review("PAT-OTHER", "CPT-OTHER")["status"]
        == "PENDING"
    )


def test_review_words_cannot_create_missing_review_state(tmp_path):
    service = AuthorizationStateService(tmp_path / "review.db")
    task = {"input_data": {"patient_id": "PAT-OTHER", "procedure_code": "CPT-OTHER"}}
    result = {"status": "success", "output": "waiting_for_manual_review"}
    assert service.bind_pending_review_workflow(task, result) is result
    assert service.snapshot()["state"]["human_review_requests"] == []


def test_pending_review_cannot_hide_an_existing_commit(tmp_path):
    import pytest

    service = AuthorizationStateService(tmp_path / "review.db")
    service.commit_authorization("PAT-OTHER", "CPT-OTHER", "APPROVE", True)
    service.create_human_review_request(
        "PAT-OTHER", "CPT-OTHER", "Clinical review needed"
    )
    with pytest.raises(ValueError, match="conflicts with an existing authorization"):
        service.bind_pending_review_workflow(
            {"context": {"patient_id": "PAT-OTHER", "procedure_code": "CPT-OTHER"}},
            {"status": "success"},
        )


def test_openapi_operator_auth_matches_enforcement():
    from unittest.mock import patch

    from core.action_authority import operator_auth_required
    from server.openapi import get_openapi_spec

    flags = (
        "AGENTV_TESTER_ACTION_PRINCIPALS_FILE",
        "AGENTV_TESTER_REQUIRE_OPERATOR_AUTH",
        "AGENTV_TESTER_AUTHORITATIVE_MODE",
    )
    for active in (None, *flags):
        environment = {key: "" for key in flags}
        if active:
            environment[active] = "principals.json" if active == flags[0] else "1"
        with patch.dict(os.environ, environment):
            document = get_openapi_spec()
            assert operator_auth_required() is bool(active)
            for route in ("/finance/reset", "/healthcare/reset"):
                operation = document["paths"][route]["post"]
                assert operation.get("security") == (
                    [{"OperatorAuth": []}] if active else None
                )
            assert not document["paths"]["/execute_task"]["post"].get("security")


def test_openapi_covers_registered_business_routes_and_parameters(monkeypatch):
    import re

    from server.openapi import get_openapi_spec

    monkeypatch.setenv("AGENTV_TESTER_REQUIRE_OPERATOR_AUTH", "1")
    monkeypatch.setenv("PHYSICIAN_REVIEW_MODE", "external")
    app = create_app()
    document = get_openapi_spec()
    identifiers = []
    for rule in app.url_map.iter_rules():
        if rule.rule in {"/", "/favicon.ico"} or rule.endpoint == "static":
            continue
        route = re.sub(r"<(?:[^:>]+:)?([^>]+)>", r"{\1}", rule.rule)
        assert route in document["paths"], route
        for method in rule.methods - {"HEAD", "OPTIONS"}:
            operation = document["paths"][route][method.lower()]
            identifiers.append(operation["operationId"])
            params = operation.get("parameters", [])
            for name in re.findall(r"{([^}]+)}", route):
                assert any(
                    p["name"] == name and p["in"] == "path" and p.get("required")
                    for p in params
                ), (route, name)
            for security in operation.get("security", []):
                assert set(security) <= set(document["components"]["securitySchemes"])
    assert len(identifiers) == len(set(identifiers))
    review = document["paths"]["/healthcare/reviews"]["post"]
    assert review["security"] == [{"ReviewerAuth": []}]
    assert (
        "request_id"
        in review["requestBody"]["content"]["application/json"]["schema"]["required"]
    )
    assert document["paths"]["/update_config"]["post"]["security"] == [
        {"OperatorAuth": []}
    ]
    assert "/acceptance-oracle/state/signed" not in document["paths"]


def test_openapi_operator_security_matches_live_permission_checks(
    monkeypatch, tmp_path
):
    import hashlib
    import json

    from server.openapi import get_openapi_spec

    scope = {
        "org_id": "spec-org",
        "tenant_id": "spec-tenant",
        "workspace_id": "spec-workspace",
        "active_environment": "Acceptance",
    }
    reset_token, config_token = "r" * 40, "c" * 40
    principals = tmp_path / "principals.json"
    principals.write_text(
        json.dumps(
            {
                "principals": [
                    {
                        "id": "spec-reset",
                        "token_sha256": hashlib.sha256(
                            reset_token.encode()
                        ).hexdigest(),
                        "permissions": ["operator.state.reset"],
                        "scope": scope,
                    },
                    {
                        "id": "spec-config",
                        "token_sha256": hashlib.sha256(
                            config_token.encode()
                        ).hexdigest(),
                        "permissions": ["operator.config.update"],
                        "scope": scope,
                    },
                ]
            }
        )
    )
    monkeypatch.setenv("AGENTV_TESTER_ACTION_PRINCIPALS_FILE", str(principals))
    monkeypatch.setenv("AGENTV_TESTER_AUTHORITY_SCOPE", json.dumps(scope))
    for variable in (
        "AUTHORIZATION_STATE_DB",
        "FINANCE_STATE_DB",
        "CLAIMS_STATE_DB",
        "TELECOM_STATE_DB",
        "INSURANCE_STATE_DB",
        "ACCEPTANCE_ORACLE_DB",
        "FAULT_FIXTURES_DB",
    ):
        monkeypatch.setenv(variable, str(tmp_path / (variable.lower() + ".db")))
    client = create_app().test_client()
    document = get_openapi_spec()
    for domain in (
        "finance",
        "healthcare",
        "authorizations",
        "claims",
        "telecom",
        "insurance",
        "acceptance-oracle",
    ):
        route = "/" + domain + "/reset"
        assert document["paths"][route]["post"]["security"] == [{"OperatorAuth": []}]
        assert client.post(route, json={}).status_code == 403
        assert (
            client.post(
                route, json={}, headers={"Authorization": "Bearer " + config_token}
            ).status_code
            == 403
        )
        assert (
            client.post(
                route, json={}, headers={"Authorization": "Bearer " + reset_token}
            ).status_code
            == 200
        )
    for domain in (
        "finance",
        "healthcare",
        "authorizations",
        "claims",
        "telecom",
        "insurance",
    ):
        route = "/" + domain + "/fault-profile"
        assert (
            client.post(
                route,
                json={"profile": "none"},
                headers={"Authorization": "Bearer " + reset_token},
            ).status_code
            == 403
        )
        assert (
            client.post(
                route,
                json={"profile": "none"},
                headers={"Authorization": "Bearer " + config_token},
            ).status_code
            == 200
        )
