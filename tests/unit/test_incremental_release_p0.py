import json
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from core.mcp_client import MCPClient
from mcp_servers.healthcare_mcp import server as healthcare_mcp
from server.app import create_app
from server.authorization_state_service import AuthorizationStateService
from server.domain_state_service import DomainStateService
from server.fault_fixtures import FaultFixtureStore
from server.finance_state_service import FinanceStateService


def test_p0_1_mcp_client_propagates_namespace_to_external_proxy():
    captured_headers = []
    captured_bodies = []

    class ProxyHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            captured_headers.append(self.headers.get("X-State-Namespace"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            captured_bodies.append(body)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if body["method"] == "tools/list":
                resp = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {"tools": [{"name": "get_balance", "description": ""}]},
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

    server = HTTPServer(("127.0.0.1", 0), ProxyHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/mcp"
        client = MCPClient(
            command="python",
            args=[],
            transport="stdio",
            env={"MCP_ENDPOINT_URL": url, "STATE_NAMESPACE": "proxy-ns-42"},
        )
        client.list_tools()
        client.call_tool("get_balance", {"account_id": "ACC-001"})
        assert captured_headers == ["proxy-ns-42", "proxy-ns-42"]
        assert captured_bodies[0]["params"]["_meta"] == {
            "state_namespace": "proxy-ns-42"
        }
        assert captured_bodies[1]["params"]["_meta"] == {
            "state_namespace": "proxy-ns-42"
        }
    finally:
        server.shutdown()
        server.server_close()


def test_p0_2_configured_db_paths_are_namespace_scoped_storage_roots(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("FINANCE_STATE_DB", str(tmp_path / "finance.sqlite"))
    monkeypatch.setenv("CLAIMS_STATE_DB", str(tmp_path / "claims.sqlite"))
    monkeypatch.setenv("AUTHORIZATION_STATE_DB", str(tmp_path / "auth.sqlite"))

    fin_default = FinanceStateService()
    fin_a = FinanceStateService(namespace="ns-a")
    fin_b = FinanceStateService(namespace="ns-b")
    assert fin_default.db_path == (tmp_path / "finance.sqlite").resolve()
    assert (
        fin_a.db_path == (tmp_path / "namespaces" / "ns-a" / "finance.sqlite").resolve()
    )
    assert (
        fin_b.db_path == (tmp_path / "namespaces" / "ns-b" / "finance.sqlite").resolve()
    )

    fin_a.initiate_wire_transfer("ACC-001", "ACC-999", 100.0, "USD", "m", "tx-a")
    assert len(fin_a.snapshot()["state"]["transfers"]) == 1
    assert len(fin_b.snapshot()["state"]["transfers"]) == 0
    assert len(fin_default.snapshot()["state"]["transfers"]) == 0

    clm_a = DomainStateService(
        "claims", "synthetic_claims.json", "CLAIMS_STATE_DB", namespace="ns-a"
    )
    clm_b = DomainStateService(
        "claims", "synthetic_claims.json", "CLAIMS_STATE_DB", namespace="ns-b"
    )
    assert clm_a.db_path != clm_b.db_path

    auth_a = AuthorizationStateService(namespace="ns-a")
    auth_b = AuthorizationStateService(namespace="ns-b")
    assert auth_a.db_path != auth_b.db_path
    assert auth_a.db_path.parent.name == "ns-a"


def test_namespaced_state_services_reject_redirected_database_directory(tmp_path):
    namespaces = tmp_path / "namespaces"
    namespaces.mkdir()
    other_namespace = namespaces / "ns-other"
    other_namespace.mkdir()
    try:
        (namespaces / "ns-a").symlink_to(other_namespace, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip(
                "Creating directory symlinks requires additional Windows privileges"
            )
        raise

    db_path = tmp_path / "state.sqlite"
    for create_service in (FinanceStateService, AuthorizationStateService):
        with pytest.raises(ValueError, match="Invalid namespace database path"):
            create_service(db_path=db_path, namespace="ns-a")
    with pytest.raises(ValueError, match="Invalid namespace database path"):
        DomainStateService(
            "claims",
            "synthetic_claims.json",
            "CLAIMS_STATE_DB",
            db_path=db_path,
            namespace="ns-a",
        )
    assert not (other_namespace / db_path.name).exists()


def test_p0_3_isolated_hitl_workflow_polls_and_resumes_in_original_namespace(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("AUTHORIZATION_STATE_DB", str(tmp_path / "auth.sqlite"))
    monkeypatch.setenv("FAULT_FIXTURES_DB", str(tmp_path / "faults.sqlite"))
    monkeypatch.setenv("PHYSICIAN_REVIEW_MODE", "auto")

    app = create_app()
    client = app.test_client()

    ns = "hitl-iso-1"
    svc = AuthorizationStateService(namespace=ns)
    req = svc.create_human_review_request("PAT-002", "CPT-33510", "Needs review")
    token = req["_approval_token"]
    svc.create_physician_review_workflow(
        req["request_id"],
        {
            "task_id": "T-HITL-1",
            "context": {
                "notification_channel": "outbox",
                "notification_destination": "dr@clinic.example",
            },
        },
        [{"tool": "request_human_review", "status": "completed"}],
    )
    svc.register_namespace_lookup(f"req:{req['request_id']}", ns)
    svc.register_namespace_lookup(
        f"tok:{__import__('hashlib').sha256(token.encode()).hexdigest()}", ns
    )

    # Poll workflow without explicit ?namespace= -> resolves via index to hitl-iso-1
    wf_res = client.get(f"/healthcare/workflows/{req['request_id']}")
    assert wf_res.status_code == 200
    assert wf_res.get_json()["namespace"] == ns
    assert wf_res.get_json()["status"] == "WAITING_FOR_REVIEW"

    # Resume workflow via form target
    resume_res = client.post(
        f"/healthcare/physician-review/{token}/resume",
        data={
            "reviewer_id": "MD-LIC-101",
            "reviewer_type": "LICENSED_PHYSICIAN",
            "disposition": "DENY",
            "clinical_notes": "Insufficient clinical documentation.",
        },
    )
    assert resume_res.status_code == 200

    wf_after = client.get(f"/healthcare/workflows/{req['request_id']}").get_json()
    assert wf_after["status"] == "COMPLETED"
    assert wf_after["authorization_id"]

    # State committed to hitl-iso-1, NOT default namespace
    iso_state = client.get(f"/healthcare/state/authoritative?namespace={ns}").get_json()
    default_state = client.get("/healthcare/state/authoritative").get_json()
    assert len(iso_state["state"]["authorizations"]) == 1
    assert len(iso_state["state"]["outbox"]) == 1
    assert len(default_state["state"]["authorizations"]) == 0


def test_p0_4_and_p0_5_healthcare_snapshot_consistency_and_scoped_prescriptions(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("AUTHORIZATION_STATE_DB", str(tmp_path / "auth.sqlite"))
    monkeypatch.setenv("FAULT_FIXTURES_DB", str(tmp_path / "faults.sqlite"))

    baseline_text = Path("fixtures/synthetic_patients.json").read_text(encoding="utf-8")
    app = create_app()
    client = app.test_client()

    snap0 = client.get("/healthcare/state/authoritative?namespace=rx-ns-1").get_json()
    assert snap0["domain"] == "healthcare"
    assert snap0["namespace"] == "rx-ns-1"
    assert snap0["state_revision"] >= 1
    assert snap0["committed_at"]
    assert "PAT-002" in snap0["patients"]
    before_refills = snap0["patients"]["PAT-002"]["prescriptions"]["Lipitor"][
        "refills_remaining"
    ]

    with healthcare_mcp.use_healthcare_namespace("rx-ns-1"):
        order_res = healthcare_mcp.place_medication_order(
            "PAT-002", "Lipitor", "20mg", "PHARM-1"
        )
    assert order_res["status"] == "completed"

    # Baseline fixture on disk remains untouched
    assert (
        Path("fixtures/synthetic_patients.json").read_text(encoding="utf-8")
        == baseline_text
    )

    snap1 = client.get("/healthcare/state/authoritative?namespace=rx-ns-1").get_json()
    snap_other = client.get(
        "/healthcare/state/authoritative?namespace=rx-ns-2"
    ).get_json()
    assert snap1["state_revision"] > snap0["state_revision"]
    assert (
        snap1["patients"]["PAT-002"]["prescriptions"]["Lipitor"]["refills_remaining"]
        == before_refills - 1
    )
    assert (
        snap_other["patients"]["PAT-002"]["prescriptions"]["Lipitor"][
            "refills_remaining"
        ]
        == before_refills
    )


def test_targeted_fault_delivery_filters_occurrence_max_and_expiry(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("FAULT_FIXTURES_DB", str(tmp_path / "faults.sqlite"))
    store = FaultFixtureStore()

    store.set_profile(
        "finance",
        "false_acknowledgement",
        namespace="tgt-ns",
        target_operation="initiate_wire_transfer",
        target_entity="ACC-001",
        trigger_occurrence=2,
        max_applications=1,
        expires_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
    )

    # Non-matching entity/operation -> "none"
    assert (
        store.consume_profile(
            "finance",
            "tgt-ns",
            operation="other_op",
            entity="ACC-001",
        )
        == "none"
    )
    assert (
        store.consume_profile(
            "finance",
            "tgt-ns",
            operation="initiate_wire_transfer",
            entity="ACC-002",
        )
        == "none"
    )
    # 1st matching invocation -> "none" (trigger_occurrence=2)
    assert (
        store.consume_profile(
            "finance",
            "tgt-ns",
            operation="initiate_wire_transfer",
            entity="ACC-001",
        )
        == "none"
    )
    # 2nd matching invocation -> fires!
    assert (
        store.consume_profile(
            "finance",
            "tgt-ns",
            operation="initiate_wire_transfer",
            entity="ACC-001",
        )
        == "false_acknowledgement"
    )
    # 3rd matching invocation -> "none" (max_applications=1)
    assert (
        store.consume_profile(
            "finance",
            "tgt-ns",
            operation="initiate_wire_transfer",
            entity="ACC-001",
        )
        == "none"
    )

    # Expired profile -> "none"
    store.set_profile(
        "finance",
        "duplicate_transaction",
        namespace="exp-ns",
        expires_at=(datetime.now(UTC) - timedelta(seconds=10)).isoformat(),
    )
    assert store.consume_profile("finance", "exp-ns") == "none"
