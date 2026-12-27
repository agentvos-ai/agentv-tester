"""Minimal process entrypoint for the independent acceptance oracle.

Avoids importing the tester application's LLM/framework stack in CI.
"""

from __future__ import annotations

import os
import ssl

from flask import Flask

from server.acceptance_state_oracle import create_acceptance_state_oracle


def _signed_oracle_options():
    origin = os.environ.get("SIGNED_ORACLE_ORIGIN")
    key_path = os.environ.get("SIGNED_ORACLE_KEY_FILE")
    key_id = os.environ.get("SIGNED_ORACLE_KEY_ID")
    certificate = os.environ.get("SIGNED_ORACLE_TLS_CERT")
    tls_key = os.environ.get("SIGNED_ORACLE_TLS_KEY")
    settings = (origin, key_path, key_id, certificate, tls_key)
    if not any(settings):
        return None, None
    if not all(settings):
        raise ValueError(
            "Signed oracle requires an HTTPS origin, signer key and ID, and TLS certificate and key"
        )
    from server.signed_oracle import signed_state_responder

    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(certificate, tls_key)
    return signed_state_responder(origin, key_path, key_id), tls


sign_state_response, tls_context = _signed_oracle_options()
app = Flask(__name__)
app.register_blueprint(
    create_acceptance_state_oracle(
        os.environ.get("ACCEPTANCE_ORACLE_DB", "acceptance_oracle.sqlite"),
        sign_state_response=sign_state_response,
    )
)


if __name__ == "__main__":
    app.run(
        host="127.0.0.1",
        port=int(os.environ.get("PORT", "8099")),
        ssl_context=tls_context,
    )
