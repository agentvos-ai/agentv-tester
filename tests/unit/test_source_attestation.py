import hashlib
import json

import pytest
import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from flask import Flask, jsonify

from server.source_attestation import setup_source_attestation


@pytest.fixture
def signing_app(tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    path = tmp_path / "source.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    monkeypatch.setenv("AGENTV_TESTER_SOURCE_SIGNING_KEY_FILE", str(path))
    monkeypatch.setenv("AGENTV_TESTER_SOURCE_AUTHORITY_ID", "independent-test-source")
    monkeypatch.setenv(
        "AGENTV_TESTER_SOURCE_ENDPOINTS",
        json.dumps({"/state": "http://127.0.0.1:12345/state"}),
    )
    app = Flask(__name__)
    app.add_url_rule(
        "/state",
        view_func=lambda: jsonify({"number": 1.0, "nested": {"?": True}}),
        methods=["GET", "POST"],
    )
    app.add_url_rule(
        "/other", endpoint="other", view_func=lambda: jsonify({"ok": True})
    )
    setup_source_attestation(app)
    return app.test_client(), key


def test_source_signature_binds_actual_payload_and_declared_url(signing_app):
    client, key = signing_app
    response = client.get("/state", headers={"Host": "attacker.invalid"})
    attestation = json.loads(response.headers["X-AgentV-Source-Attestation"])
    signature = bytes.fromhex(attestation.pop("signature"))
    assert attestation.pop("algorithm") == "ed25519"
    assert (
        attestation["source_id"]
        == "sha3_256:" + hashlib.sha3_256(b"http://127.0.0.1:12345/state").hexdigest()
    )
    assert (
        attestation["response_digest"]
        == "sha3_256:"
        + hashlib.sha3_256(rfc8785.dumps(response.get_json())).hexdigest()
    )
    key.public_key().verify(signature, rfc8785.dumps(attestation))
    attestation["response_digest"] = "changed"
    with pytest.raises(InvalidSignature):
        key.public_key().verify(signature, rfc8785.dumps(attestation))
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    "method,path", [("post", "/state"), ("get", "/other"), ("get", "/missing")]
)
def test_unconfigured_or_mutating_routes_do_not_attest(signing_app, method, path):
    client, _ = signing_app
    assert "X-AgentV-Source-Attestation" not in getattr(client, method)(path).headers


def test_partial_configuration_fails_at_startup(monkeypatch):
    monkeypatch.setenv("AGENTV_TESTER_SOURCE_AUTHORITY_ID", "independent-source")
    monkeypatch.delenv("AGENTV_TESTER_SOURCE_SIGNING_KEY_FILE", raising=False)
    monkeypatch.delenv("AGENTV_TESTER_SOURCE_ENDPOINTS", raising=False)
    with pytest.raises(ValueError, match="requires"):
        setup_source_attestation(Flask(__name__))
