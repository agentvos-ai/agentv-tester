"""Standards-only response signing for the standalone HTTPS fixture oracle."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from flask import Response, abort, request
from http_message_signatures import HTTPMessageSigner, MappingKeyResolver, algorithms

_ROUTE = "/acceptance-oracle/state/signed"
_CHALLENGE = re.compile(rb"challenge=[0-9a-f]{32}")
_COVERAGE = ('"@method";req', '"@target-uri";req', "@status", "content-type")


def signed_state_responder(origin: str, key_file: str, key_id: str):
    parsed = urlsplit(origin)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or origin != f"https://{parsed.netloc}"
    ):
        raise ValueError("Signed oracle requires an exact HTTPS origin")
    key = serialization.load_pem_private_key(Path(key_file).read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey) or not key_id.strip():
        raise ValueError("Signed oracle requires an Ed25519 key and nonempty key ID")
    signer = HTTPMessageSigner(
        signature_algorithm=algorithms.ED25519,
        key_resolver=MappingKeyResolver(
            private_keys={key_id: key}, public_keys={key_id: key.public_key()}
        ),
    )

    def sign(response: Response) -> Response:
        if request.method != "GET" or not _CHALLENGE.fullmatch(request.query_string):
            abort(400, "A fresh hexadecimal challenge is required")
        target = f"{origin}{_ROUTE}?{request.query_string.decode('ascii')}"
        if not request.is_secure or request.url != target:
            abort(400, "Request does not match the signed oracle URL")
        message = SimpleNamespace(
            status_code=response.status_code,
            headers=dict(response.headers.items()),
            request=SimpleNamespace(method="GET", url=target, headers={}),
        )
        now = datetime.now(UTC)
        signer.sign(
            message,
            key_id=key_id,
            created=now,
            expires=now + timedelta(seconds=60),
            covered_component_ids=_COVERAGE,
            body=response.get_data(),
        )
        response.headers.update(message.headers)
        return response

    return sign
