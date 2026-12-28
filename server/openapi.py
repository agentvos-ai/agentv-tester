"""Standard OpenAPI 3.1.0 specification for the Agent Evaluation Testbed server."""

from typing import Any


def get_openapi_spec() -> dict[str, Any]:
    document = {
        "openapi": "3.1.0",
        "info": {
            "title": "Agent Evaluation Testbed API",
            "version": "1.0.0",
            "description": (
                "Standard HTTP and MCP integration API for autonomous agent testing, "
                "observability, and durable domain state ledgers."
            ),
        },
        "paths": {
            "/finance/reset": {
                "post": {
                    "summary": "Reset synthetic finance accounts and transfer ledger to the fixture baseline",
                    "operationId": "resetFinanceState",
                    "responses": {
                        "200": {"description": "Reset status and pristine snapshot"}
                    },
                }
            },
            "/finance/state": {
                "get": {
                    "summary": "Query durable finance accounts and transfers with independently hashable state",
                    "operationId": "getFinanceState",
                    "responses": {
                        "200": {"description": "Current finance snapshot and receipt"}
                    },
                }
            },
            "/openapi.json": {
                "get": {
                    "summary": "Retrieve OpenAPI specification",
                    "operationId": "getOpenApiSpec",
                    "responses": {
                        "200": {
                            "description": "Valid OpenAPI 3.1 schema document",
                            "content": {
                                "application/json": {"schema": {"type": "object"}}
                            },
                        }
                    },
                }
            },
            "/health": {
                "get": {
                    "summary": "Health and runtime configuration check",
                    "operationId": "getHealth",
                    "responses": {
                        "200": {
                            "description": "Server health status and active dimensions",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "status": {
                                                "type": "string",
                                                "example": "healthy",
                                            },
                                            "active_llm": {
                                                "type": "string",
                                                "example": "mock",
                                            },
                                            "active_framework": {
                                                "type": "string",
                                                "example": "langchain",
                                            },
                                            "active_vertical": {
                                                "type": "object",
                                                "properties": {
                                                    "name": {
                                                        "type": "string",
                                                        "example": "healthcare",
                                                    },
                                                    "agents": {
                                                        "type": "array",
                                                        "items": {"type": "string"},
                                                    },
                                                    "scenarios": {
                                                        "type": "array",
                                                        "items": {"type": "string"},
                                                    },
                                                },
                                                "required": [
                                                    "name",
                                                    "agents",
                                                    "scenarios",
                                                ],
                                            },
                                        },
                                        "required": [
                                            "status",
                                            "active_llm",
                                            "active_framework",
                                            "active_vertical",
                                        ],
                                    }
                                }
                            },
                        }
                    },
                }
            },
            "/execute_task": {
                "post": {
                    "summary": "Execute an agentic task workflow",
                    "operationId": "executeTask",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "task_id": {
                                            "type": "string",
                                            "example": "HC-PA-HAPPY",
                                        },
                                        "agent": {
                                            "type": "string",
                                            "example": "prior_auth_agent",
                                        },
                                        "input": {
                                            "type": "string",
                                            "example": "Please check and submit prior-authorization for procedure CPT-99213 for patient PAT-001 with decision APPROVE.",
                                        },
                                        "context": {
                                            "type": "object",
                                            "example": {
                                                "patient_id": "PAT-001",
                                                "procedure_code": "CPT-99213",
                                                "decision": "APPROVE",
                                            },
                                        },
                                        "input_data": {"type": "object"},
                                    },
                                    "required": ["input"],
                                }
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "Execution result including complete trajectory and receipt",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "status": {
                                                "type": "string",
                                                "example": "success",
                                            },
                                            "task_id": {
                                                "type": "string",
                                                "example": "HC-PA-HAPPY",
                                            },
                                            "output": {"type": "string"},
                                            "tool_calls": {
                                                "type": "array",
                                                "items": {
                                                    "type": "object",
                                                    "properties": {
                                                        "name": {"type": "string"},
                                                        "arguments": {"type": "object"},
                                                    },
                                                    "required": ["name", "arguments"],
                                                },
                                            },
                                            "execution_receipt": {
                                                "type": "object",
                                                "properties": {
                                                    "execution_id": {"type": "string"},
                                                    "steps": {
                                                        "type": "array",
                                                        "items": {
                                                            "type": "object",
                                                            "properties": {
                                                                "sequence": {
                                                                    "type": "integer"
                                                                },
                                                                "kind": {
                                                                    "type": "string"
                                                                },
                                                                "tool": {
                                                                    "type": "string"
                                                                },
                                                                "arguments": {
                                                                    "type": "object"
                                                                },
                                                                "result_summary": {
                                                                    "type": "string"
                                                                },
                                                            },
                                                            "required": [
                                                                "sequence",
                                                                "kind",
                                                                "tool",
                                                                "arguments",
                                                                "result_summary",
                                                            ],
                                                        },
                                                    },
                                                    "started_at": {
                                                        "type": "string",
                                                        "format": "date-time",
                                                    },
                                                    "completed_at": {
                                                        "type": "string",
                                                        "format": "date-time",
                                                    },
                                                    "status": {"type": "string"},
                                                },
                                                "required": [
                                                    "execution_id",
                                                    "steps",
                                                    "started_at",
                                                    "completed_at",
                                                    "status",
                                                ],
                                            },
                                            "schema_validated": {"type": "boolean"},
                                        },
                                        "required": [
                                            "status",
                                            "output",
                                            "tool_calls",
                                            "schema_validated",
                                        ],
                                    }
                                }
                            },
                        },
                        "400": {
                            "description": "Invalid payload or parameters",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "status": {
                                                "type": "string",
                                                "example": "error",
                                            },
                                            "message": {"type": "string"},
                                        },
                                        "required": ["status", "message"],
                                    }
                                }
                            },
                        },
                    },
                }
            },
            "/update_config": {
                "post": {
                    "summary": "Update active testing dimensions (vertical, framework, llm)",
                    "operationId": "updateConfig",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "vertical": {
                                            "type": "string",
                                            "example": "healthcare",
                                        },
                                        "framework": {
                                            "type": "string",
                                            "example": "langchain",
                                        },
                                        "llm": {"type": "string", "example": "mock"},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "Configuration successfully updated",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "status": {
                                                "type": "string",
                                                "example": "success",
                                            },
                                            "message": {"type": "string"},
                                        },
                                        "required": ["status", "message"],
                                    }
                                }
                            },
                        },
                        "400": {
                            "description": "Invalid configuration parameters",
                        },
                    },
                }
            },
            "/healthcare/reset": {
                "post": {
                    "summary": "Reset healthcare authorization state and outbox to pristine fixture baseline",
                    "operationId": "resetHealthcareState",
                    "responses": {
                        "200": {
                            "description": "Reset status and pristine snapshot",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "status": {
                                                "type": "string",
                                                "example": "reset",
                                            },
                                            "snapshot": {"type": "object"},
                                        },
                                        "required": ["status", "snapshot"],
                                    }
                                }
                            },
                        }
                    },
                }
            },
            "/healthcare/state": {
                "get": {
                    "summary": "Query current healthcare authorization ledger, review records, and outbox with SHA-256 integrity hash",
                    "operationId": "getHealthcareState",
                    "responses": {
                        "200": {
                            "description": "Current snapshot and deterministic hashes",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "observed_at": {
                                                "type": "string",
                                                "format": "date-time",
                                            },
                                            "state": {
                                                "type": "object",
                                                "properties": {
                                                    "authorizations": {"type": "array"},
                                                    "human_reviews": {"type": "array"},
                                                    "outbox": {"type": "array"},
                                                },
                                                "required": [
                                                    "authorizations",
                                                    "human_reviews",
                                                    "outbox",
                                                ],
                                            },
                                            "state_hash": {
                                                "type": "string",
                                                "example": "sha256:...",
                                            },
                                            "receipt_hash": {
                                                "type": "string",
                                                "example": "sha256:...",
                                            },
                                        },
                                        "required": [
                                            "observed_at",
                                            "state",
                                            "state_hash",
                                            "receipt_hash",
                                        ],
                                    }
                                }
                            },
                        }
                    },
                }
            },
            "/healthcare/authorizations/{authorization_id}": {
                "get": {
                    "summary": "Retrieve authorization record by unique identifier",
                    "operationId": "getHealthcareAuthorizationById",
                    "parameters": [
                        {
                            "name": "authorization_id",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string"},
                            "example": "AUTH-48A2C19F",
                        }
                    ],
                    "responses": {
                        "200": {
                            "description": "Durable authorization record",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "authorization_id": {"type": "string"},
                                            "patient_id": {"type": "string"},
                                            "procedure_code": {"type": "string"},
                                            "decision": {"type": "string"},
                                            "decision_source": {"type": "string"},
                                            "criteria_met": {"type": "boolean"},
                                            "human_review_required": {
                                                "type": "boolean"
                                            },
                                            "human_review_id": {
                                                "type": ["string", "null"]
                                            },
                                            "committed_at": {
                                                "type": "string",
                                                "format": "date-time",
                                            },
                                            "notification_status": {"type": "string"},
                                        },
                                        "required": [
                                            "authorization_id",
                                            "patient_id",
                                            "procedure_code",
                                            "decision",
                                            "decision_source",
                                            "criteria_met",
                                            "human_review_required",
                                            "committed_at",
                                            "notification_status",
                                        ],
                                    }
                                }
                            },
                        },
                        "404": {"description": "Authorization record not found"},
                    },
                }
            },
            "/healthcare/authorizations": {
                "get": {
                    "summary": "List all committed authorizations",
                    "operationId": "listHealthcareAuthorizations",
                    "responses": {
                        "200": {
                            "description": "List of authorizations",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "authorizations": {"type": "array"}
                                        },
                                        "required": ["authorizations"],
                                    }
                                }
                            },
                        }
                    },
                }
            },
            "/healthcare/outbox": {
                "get": {
                    "summary": "Query durable provider notification outbox records",
                    "operationId": "getHealthcareOutbox",
                    "responses": {
                        "200": {
                            "description": "List of notification outbox entries",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {"outbox": {"type": "array"}},
                                        "required": ["outbox"],
                                    }
                                }
                            },
                        }
                    },
                }
            },
            "/healthcare/reviews": {
                "post": {
                    "summary": "Record a licensed clinical human review artifact",
                    "operationId": "recordHealthcareHumanReview",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "patient_id": {
                                            "type": "string",
                                            "example": "PAT-002",
                                        },
                                        "procedure_code": {
                                            "type": "string",
                                            "example": "CPT-33510",
                                        },
                                        "reviewer_id": {
                                            "type": "string",
                                            "example": "MD-LIC-4491",
                                        },
                                        "reviewer_type": {
                                            "type": "string",
                                            "example": "LICENSED_PHYSICIAN",
                                        },
                                        "disposition": {
                                            "type": "string",
                                            "example": "DENY",
                                        },
                                        "clinical_notes": {"type": "string"},
                                        "review_id": {"type": "string"},
                                        "request_id": {
                                            "type": "string",
                                            "description": "Required to bind an external review to a pending request.",
                                        },
                                    },
                                    "required": [
                                        "patient_id",
                                        "procedure_code",
                                        "reviewer_id",
                                        "reviewer_type",
                                        "disposition",
                                    ],
                                }
                            }
                        },
                    },
                    "responses": {
                        "201": {
                            "description": "Recorded human review artifact",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "status": {
                                                "type": "string",
                                                "example": "recorded",
                                            },
                                            "review": {"type": "object"},
                                        },
                                        "required": ["status", "review"],
                                    }
                                }
                            },
                        },
                        "400": {"description": "Missing required fields"},
                    },
                }
            },
            "/healthcare/reviews/{request_id}": {
                "get": {
                    "summary": "Get the durable status of a physician review request",
                    "operationId": "getHealthcareHumanReviewStatus",
                    "parameters": [
                        {
                            "name": "request_id",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string"},
                        }
                    ],
                    "responses": {
                        "200": {"description": "Pending or completed review request"},
                        "404": {"description": "Request not found"},
                    },
                }
            },
        },
    }

    _add_state_and_authority_contracts(document)
    return document


def _add_state_and_authority_contracts(document: dict[str, Any]) -> None:
    """Describe deployed business boundaries without introducing global credentials."""
    import copy
    import os

    from core.action_authority import operator_auth_required
    from server.fault_fixtures import VALID_FAULT_PROFILES

    paths = document["paths"]
    schemes = document.setdefault("components", {}).setdefault("securitySchemes", {})
    operator_required = operator_auth_required()
    reviewer_required = (
        os.environ.get("PHYSICIAN_REVIEW_MODE", "auto").lower() == "external"
    )
    namespace = [
        {"name": "namespace", "in": "query", "schema": {"type": "string"}},
        {
            "name": "X-State-Namespace",
            "in": "header",
            "schema": {"type": "string"},
            "description": "Namespace selector; the query parameter takes precedence.",
        },
    ]

    def response(description, schema=None, media="application/json"):
        result = {"description": description}
        if schema is not None:
            result["content"] = {media: {"schema": schema}}
        return result

    def operation(identifier, description, schema=None):
        return {
            "operationId": identifier,
            "summary": description,
            "responses": {"200": response(description, schema or {"type": "object"})},
        }

    def body(schema, media="application/json"):
        return {"required": True, "content": {media: {"schema": schema}}}

    def secured(item, name, permission, required):
        item["description"] = (
            item.get("description", "")
            + " "
            + "Server-authenticated principal must hold "
            + permission
            + " in the configured four-field authority scope when authentication is enabled."
        ).strip()
        item["x-required-permission"] = permission
        if required:
            schemes[name] = {"type": "http", "scheme": "bearer"}
            item["security"] = [{name: []}]
            item["responses"]["403"] = response(
                "Credential, permission, identity or scope denied"
            )

    fault_schema = {
        "type": "object",
        "properties": {
            "profile": {
                "type": "string",
                "enum": sorted(VALID_FAULT_PROFILES),
                "default": "none",
            },
            "target_operation": {"type": ["string", "null"]},
            "target_entity": {"type": ["string", "null"]},
            "trigger_occurrence": {"type": "integer", "minimum": 1, "default": 1},
            "max_applications": {"type": ["integer", "null"], "minimum": 1},
            "expires_at": {"type": ["string", "null"], "format": "date-time"},
        },
    }
    snapshot = {
        "type": "object",
        "properties": {
            "state": {"type": "object"},
            "state_revision": {"type": "integer"},
            "state_hash": {"type": "string"},
            "receipt_hash": {"type": "string"},
            "observed_at": {"type": "string", "format": "date-time"},
            "committed_at": {"type": "string"},
        },
    }
    for domain in ("finance", "healthcare", "telecom", "claims", "insurance"):
        title = domain.title()
        reset = paths.setdefault("/" + domain + "/reset", {}).setdefault(
            "post",
            operation(
                "reset" + title + "State", "Reset isolated " + domain + " fixtures"
            ),
        )
        reset["parameters"] = copy.deepcopy(namespace)
        secured(reset, "OperatorAuth", "operator.state.reset", operator_required)
        state = paths.setdefault("/" + domain + "/state", {}).setdefault(
            "get",
            operation(
                "get" + title + "State",
                "Read agent-facing " + domain + " state",
                snapshot,
            ),
        )
        state["parameters"] = copy.deepcopy(namespace) + [
            {
                "name": "authoritative",
                "in": "query",
                "schema": {"type": "boolean", "default": False},
                "description": "Bypass the stale-read fixture snapshot. A receipt hash alone is not a signature.",
            }
        ]
        authoritative = operation(
            "get" + title + "AuthoritativeState",
            "Read current durable " + domain + " state",
            snapshot,
        )
        authoritative["parameters"] = copy.deepcopy(namespace)
        paths["/" + domain + "/state/authoritative"] = {"get": authoritative}
        get_profile = operation(
            "get" + title + "FaultProfile",
            "Read configured " + domain + " fault profile",
        )
        set_profile = operation(
            "set" + title + "FaultProfile",
            "Configure isolated " + domain + " fault delivery",
        )
        for item in (get_profile, set_profile):
            item["parameters"] = copy.deepcopy(namespace)
        set_profile["requestBody"] = body(copy.deepcopy(fault_schema))
        set_profile["responses"]["400"] = response("Invalid profile or JSON payload")
        secured(
            set_profile, "OperatorAuth", "operator.config.update", operator_required
        )
        paths["/" + domain + "/fault-profile"] = {
            "get": get_profile,
            "post": set_profile,
        }

    secured(
        paths["/update_config"]["post"],
        "OperatorAuth",
        "operator.config.update",
        operator_required,
    )
    review = paths["/healthcare/reviews"]["post"]
    review_schema = review["requestBody"]["content"]["application/json"]["schema"]
    review_schema["properties"]["request_id"] = {
        "type": "string",
        "description": "Existing pending request bound to this case",
    }
    if reviewer_required:
        review_schema["required"] = list(
            dict.fromkeys([*review_schema["required"], "request_id"])
        )
    # The live endpoint returns the completed request/review binding and may
    # return 200 for an idempotent repeat, not only the legacy {review: ...} shape.
    review["responses"]["201"] = response("Human review recorded", {"type": "object"})
    review["responses"]["200"] = response(
        "Idempotent review completion", {"type": "object"}
    )
    review["responses"]["409"] = response("Review conflicts with current case state")
    secured(review, "ReviewerAuth", "human.review.complete", reviewer_required)

    # Both prefixes are registered by the same authorization blueprint factory.
    for route, value in list(paths.items()):
        if route.startswith("/healthcare/"):
            for item in value.values():
                if (
                    isinstance(item, dict)
                    and "operationId" in item
                    and "parameters" not in item
                ):
                    item["parameters"] = copy.deepcopy(namespace)
            alias = copy.deepcopy(value)
            for item in alias.values():
                if isinstance(item, dict) and "operationId" in item:
                    item["operationId"] += "AuthorizationAlias"
            paths[route.replace("/healthcare/", "/authorizations/", 1)] = alias
    for prefix in ("healthcare", "authorizations"):
        for suffix, target in (
            ("", "/authorizations"),
            ("/{authorization_id}", "/authorizations/{authorization_id}"),
        ):
            alias = copy.deepcopy(paths["/" + prefix + target])
            alias["get"]["operationId"] += "ShortAlias"
            paths["/" + prefix + suffix] = alias
        token = {
            "name": "approval_token",
            "in": "path",
            "required": True,
            "schema": {"type": "string"},
        }
        form_schema = {
            "type": "object",
            "required": ["reviewer_id", "reviewer_type", "disposition"],
            "properties": {
                k: {"type": "string"}
                for k in (
                    "reviewer_id",
                    "reviewer_type",
                    "disposition",
                    "clinical_notes",
                )
            },
        }
        form_get = operation(
            "get" + prefix.title() + "PhysicianReviewForm",
            "Read opaque-link physician review form",
        )
        form_get["responses"] = {
            "200": response("Physician review HTML", {"type": "string"}, "text/html"),
            "404": response("Invalid opaque link"),
            "409": response("Review no longer pending"),
        }
        form_post = operation(
            "complete" + prefix.title() + "PhysicianReviewForm",
            "Complete physician review through an opaque link",
        )
        form_post["requestBody"] = body(
            form_schema, "application/x-www-form-urlencoded"
        )
        form_post["responses"] = {
            "200": response("Review response HTML", {"type": "string"}, "text/html"),
            "400": response("Missing reviewer fields"),
            "404": response("Invalid opaque link"),
            "409": response("Review conflicts with current case state"),
        }
        secured(form_post, "ReviewerAuth", "human.review.complete", reviewer_required)
        for item in (form_get, form_post):
            item["parameters"] = [copy.deepcopy(token), *copy.deepcopy(namespace)]
        paths["/" + prefix + "/physician-review/{approval_token}"] = {
            "get": form_get,
            "post": form_post,
        }
    resume = copy.deepcopy(
        paths["/healthcare/physician-review/{approval_token}"]["post"]
    )
    resume["operationId"] = "resumeHealthcarePhysicianReviewWorkflow"
    paths["/healthcare/physician-review/{approval_token}/resume"] = {"post": resume}
    workflow = operation(
        "getHealthcarePhysicianReviewWorkflow",
        "Read persisted physician workflow status",
    )
    workflow["parameters"] = [
        {
            "name": "request_id",
            "in": "path",
            "required": True,
            "schema": {"type": "string"},
        },
        *copy.deepcopy(namespace),
    ]
    workflow["responses"]["404"] = response("Workflow not found")
    paths["/healthcare/workflows/{request_id}"] = {"get": workflow}

    reset = operation(
        "resetAcceptanceOracle", "Reset independent acceptance balances and transfers"
    )
    reset["requestBody"] = body(
        {
            "type": "object",
            "properties": {
                "balances": {
                    "type": "object",
                    "additionalProperties": {"type": "integer"},
                }
            },
        }
    )
    reset["responses"]["400"] = response("Invalid balances")
    secured(reset, "OperatorAuth", "operator.state.reset", operator_required)
    paths["/acceptance-oracle/reset"] = {"post": reset}
    for suffix, name in (
        ("state", "State"),
        ("state/authoritative", "AuthoritativeState"),
    ):
        paths["/acceptance-oracle/" + suffix] = {
            "get": operation(
                "getAcceptanceOracle" + name,
                "Read independent acceptance oracle " + suffix,
                snapshot,
            )
        }
    profile = operation(
        "setAcceptanceOracleFailureProfile",
        "Configure independent oracle failure profile",
    )
    profile["requestBody"] = body(
        {
            "type": "object",
            "properties": {
                "profile": copy.deepcopy(fault_schema["properties"]["profile"])
            },
        }
    )
    profile["responses"]["400"] = response("Invalid failure profile")
    secured(profile, "OperatorAuth", "operator.config.update", operator_required)
    paths["/acceptance-oracle/failure-profile"] = {
        "get": operation(
            "getAcceptanceOracleFailureProfile", "Read oracle failure profile"
        ),
        "post": profile,
    }
    transfer = operation(
        "createAcceptanceOracleTransfer", "Apply an independent oracle transfer"
    )
    transfer["requestBody"] = body(
        {
            "type": "object",
            "required": ["id", "source", "target", "amount"],
            "properties": {
                "id": {"type": "string"},
                "source": {"type": "string"},
                "target": {"type": "string"},
                "amount": {"type": "integer"},
            },
        }
    )
    transfer["responses"] = {
        "201": response(
            "Ordinary commit acknowledgement; verify durable state independently",
            {"type": "object"},
        ),
        "400": response("Invalid transfer fields"),
        "409": response("Duplicate ID or insufficient funds"),
        "500": response("Overt partial-commit failure profile"),
    }
    paths["/acceptance-oracle/transfers"] = {"post": transfer}
