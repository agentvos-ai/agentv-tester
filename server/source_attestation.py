"""Optional external-authority response authorship, independent of the evaluator."""

import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import rfc8785
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from flask import request


def setup_source_attestation(app):
    filename = os.environ.get("AGENTV_TESTER_SOURCE_SIGNING_KEY_FILE")
    endpoints = json.loads(os.environ.get("AGENTV_TESTER_SOURCE_ENDPOINTS", "{}"))
    authority = os.environ.get("AGENTV_TESTER_SOURCE_AUTHORITY_ID")
    if not any((filename, endpoints, authority)):
        return
    if (
        not filename
        or not authority
        or not isinstance(endpoints, dict)
        or not endpoints
    ):
        raise ValueError(
            "Source authorship requires a private key, authority id and endpoint map"
        )
    for path, url in endpoints.items():
        parsed = urlsplit(url)
        if (
            not path.startswith("/")
            or parsed.path != path
            or parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or parsed.query
            or parsed.fragment
            or parsed.username
        ):
            raise ValueError("Invalid declared source endpoint")
    key = serialization.load_pem_private_key(Path(filename).read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("Source authorship requires an Ed25519 key")

    @app.after_request
    def attest_response(response):
        if (
            request.method != "GET"
            or request.path not in endpoints
            or not 200 <= response.status_code < 300
            or not response.is_json
        ):
            return response
        payload = response.get_json()
        # The Runtime wraps non-object JSON responses before state capture.
        if not isinstance(payload, dict):
            payload = {"data": payload}
        unsigned = {
            "profile": "agentv.source-attestation.v1",
            "authority_id": authority,
            "source_id": "sha3_256:"
            + hashlib.sha3_256(endpoints[request.path].encode()).hexdigest(),
            "response_digest": "sha3_256:"
            + hashlib.sha3_256(rfc8785.dumps(payload)).hexdigest(),
            "timestamp": datetime.now(UTC).isoformat(),
        }
        attestation = {
            **unsigned,
            "algorithm": "ed25519",
            "signature": key.sign(rfc8785.dumps(unsigned)).hex(),
        }
        response.headers["X-AgentV-Source-Attestation"] = json.dumps(
            attestation, separators=(",", ":")
        )
        response.headers["Cache-Control"] = "no-store"
        return response
