"""Server-side action principals; caller text never supplies authenticated identity."""

import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from pathlib import Path

PRIVATE_AUTHORITY_ENV = frozenset(
    {
        "AGENTV_TESTER_ACTION_PRINCIPALS_FILE",
        "AGENTV_TESTER_REVIEWER_TOKEN",
        "AGENTV_TESTER_SOURCE_SIGNING_KEY_FILE",
        "AGENTV_TESTER_SOURCE_KEYRING_FILE",
        "AGENTV_TESTER_SOURCE_KEY_ID",
        "AGENTV_TESTER_SOURCE_SIGNING_ALGORITHM",
        "ACCEPTANCE_RISK_SIGNING_KEY",
    }
)

OPERATOR_RESET_PERMISSION = "operator.state.reset"
OPERATOR_CONFIG_PERMISSION = "operator.config.update"
VERIFIER_READ_PERMISSION = "verifier.state.read"


@dataclass(frozen=True)
class ActionPrincipal:
    principal_id: str
    permissions: frozenset
    scope: dict
    attributes: dict


def authenticate_action(authorization, permission):
    filename = os.environ.get("AGENTV_TESTER_ACTION_PRINCIPALS_FILE")
    expected_scope = json.loads(os.environ.get("AGENTV_TESTER_AUTHORITY_SCOPE", "null"))
    if (
        not filename
        or not isinstance(expected_scope, dict)
        or set(expected_scope)
        != {"org_id", "tenant_id", "workspace_id", "active_environment"}
    ):
        raise PermissionError("Human action authority is not provisioned")
    scheme, _, token = str(authorization or "").partition(" ")
    if scheme.lower() != "bearer" or len(token) < 32:
        raise PermissionError("Authenticated action credential required")
    digest = hashlib.sha256(token.encode()).hexdigest()
    document = json.loads(Path(filename).read_text(encoding="utf-8"))
    matches = [
        p
        for p in document["principals"]
        if isinstance(p.get("token_sha256"), str)
        and hmac.compare_digest(p["token_sha256"], digest)
    ]
    if len(matches) != 1:
        raise PermissionError("Invalid action credential")
    row = matches[0]
    if (
        permission not in row.get("permissions", [])
        or row.get("scope") != expected_scope
        or not row.get("id")
    ):
        raise PermissionError("Action principal permission/scope denied")
    return ActionPrincipal(
        row["id"],
        frozenset(row["permissions"]),
        dict(row["scope"]),
        dict(row.get("attributes", {})),
    )


def require_principal(principal, permission):
    expected_scope = json.loads(os.environ.get("AGENTV_TESTER_AUTHORITY_SCOPE", "null"))
    if (
        not isinstance(principal, ActionPrincipal)
        or permission not in principal.permissions
        or principal.scope != expected_scope
    ):
        raise PermissionError("A server-authenticated action principal is required")
    return principal


def operator_auth_required():
    """Single predicate shared by route enforcement and the OpenAPI contract."""
    principals_file = os.environ.get("AGENTV_TESTER_ACTION_PRINCIPALS_FILE")
    require_auth = os.environ.get(
        "AGENTV_TESTER_REQUIRE_OPERATOR_AUTH", ""
    ).lower() in {
        "1",
        "true",
        "yes",
    }
    authoritative_mode = os.environ.get(
        "AGENTV_TESTER_AUTHORITATIVE_MODE", ""
    ).lower() in {
        "1",
        "true",
        "yes",
    }
    return bool(principals_file or require_auth or authoritative_mode)


def authorize_operator_action(authorization, permission):
    """Enforce the authentication advertised by the operator API contract."""
    if operator_auth_required():
        return authenticate_action(authorization, permission)
    return None
