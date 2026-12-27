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


def _validate_challenge(value: str | None) -> str | None:
    if value is None or value == "":
        return None
    if (
        not isinstance(value, str)
        or len(value) > 128
        or any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in value)
    ):
        raise ValueError("Attestation challenge must be printable ASCII <= 128 chars")
    return value


def _load_signing_backend():
    algorithm = (
        os.environ.get("AGENTV_TESTER_SOURCE_SIGNING_ALGORITHM", "ed25519")
        .strip()
        .lower()
    )
    keyring_file = os.environ.get("AGENTV_TESTER_SOURCE_KEYRING_FILE")
    key_id = os.environ.get("AGENTV_TESTER_SOURCE_KEY_ID")
    filename = os.environ.get("AGENTV_TESTER_SOURCE_SIGNING_KEY_FILE")

    if keyring_file:
        keyring = json.loads(Path(keyring_file).read_text(encoding="utf-8"))
        active_kid = key_id or keyring.get("active_key_id")
        keys_map = keyring.get("keys", {})
        if not active_kid or active_kid not in keys_map:
            raise ValueError("Active key_id missing from source attestation keyring")
        key_id = str(active_kid)
        filename = str(keys_map[active_kid])

    if algorithm in {"ml-dsa", "ml-dsa-65"}:
        try:
            import oqs  # type: ignore
        except ImportError as exc:
            raise ValueError(
                "ML-DSA source attestation requested but 'oqs' library is unavailable"
            ) from exc
        if not filename:
            raise ValueError("ML-DSA source attestation requires a key file")
        secret_bytes = Path(filename).read_bytes()
        signer = oqs.Signature("ML-DSA-65", secret_key=secret_bytes)
        return "ml-dsa-65", key_id, signer.sign

    if algorithm != "ed25519":
        raise ValueError(f"Unsupported source signing algorithm: {algorithm}")

    key = serialization.load_pem_private_key(Path(filename).read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise TypeError("Source authorship requires an Ed25519 key")
    return "ed25519", key_id, key.sign


def setup_source_attestation(app):
    filename = os.environ.get("AGENTV_TESTER_SOURCE_SIGNING_KEY_FILE")
    keyring_file = os.environ.get("AGENTV_TESTER_SOURCE_KEYRING_FILE")
    endpoints = json.loads(os.environ.get("AGENTV_TESTER_SOURCE_ENDPOINTS", "{}"))
    authority = os.environ.get("AGENTV_TESTER_SOURCE_AUTHORITY_ID")
    if not any((filename, keyring_file, endpoints, authority)):
        return
    if (
        (not filename and not keyring_file)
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

    algorithm, key_id, sign_fn = _load_signing_backend()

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
        challenge = _validate_challenge(
            request.headers.get("X-Attestation-Challenge")
            or request.args.get("challenge")
        )
        unsigned = {
            "profile": "agentv.source-attestation.v1",
            "authority_id": authority,
            "source_id": "sha3_256:"
            + hashlib.sha3_256(endpoints[request.path].encode()).hexdigest(),
            "response_digest": "sha3_256:"
            + hashlib.sha3_256(rfc8785.dumps(payload)).hexdigest(),
            "timestamp": datetime.now(UTC).isoformat(),
        }
        if key_id is not None:
            unsigned["key_id"] = key_id
        if challenge is not None:
            unsigned["challenge"] = challenge
        attestation = {
            **unsigned,
            "algorithm": algorithm,
            "signature": sign_fn(rfc8785.dumps(unsigned)).hex(),
        }
        response.headers["X-AgentV-Source-Attestation"] = json.dumps(
            attestation, separators=(",", ":")
        )
        response.headers["Cache-Control"] = "no-store"
        return response
