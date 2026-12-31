# ruff: noqa: F401
import dataclasses
import json
import os
import sys
import uuid
import warnings

# Automatic Path Injection: Ensure project root is in sys.path for direct execution
from pathlib import Path

root_dir = Path(__file__).parent.parent
if str(root_dir) not in sys.path:
    sys.path.append(str(root_dir))

from typing import Any

from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request

from core.action_authority import (
    OPERATOR_CONFIG_PERMISSION,
    authorize_operator_action,
)
from core.base_llm import FallbackLLMProvider
from core.component_loader import (
    FRAMEWORK_MODULES,
    LLM_MODULES,
    ensure_framework,
    ensure_llm_provider,
    ensure_vertical_agents,
)
from core.config_loader import ConfigLoader, LLMConfig, VerticalConfig
from core.registry import (
    get_agent_class,
    get_framework_adapter,
    get_llm_provider,
    list_frameworks,
    list_llms,
)
from core.scenario_contract import compute_fixture_digests, load_scenario_contract
from server.acceptance_state_oracle import create_acceptance_state_oracle
from server.authorization_state_service import (
    AuthorizationStateService,
    PendingReviewConflictError,
    create_authorization_state_blueprint,
    create_healthcare_state_blueprint,
)
from server.domain_state_service import (
    DomainStateService,
    create_domain_state_blueprint,
)
from server.finance_state_service import create_finance_state_blueprint
from server.middleware import setup_middleware
from server.openapi import get_openapi_spec
from shims.registry import ShimRegistry

# Capture explicit CLI environment variables set before loading .env
cli_envs = {k: os.environ[k] for k in os.environ if k.startswith("ACTIVE_")}

# Load environment variables from .env if present
load_dotenv()

# Environment Audit & Purge: Ensure YAML priority by clearing persistent overrides
if cli_envs:
    # Persist the environment overrides into suite.yaml on startup
    config_path = ConfigLoader.CONFIG_DIR / "suite.yaml"
    import yaml

    try:
        with open(config_path, "r") as f:
            suite = yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError):
        suite = {}

    if "active" not in suite:
        suite["active"] = {}

    for k, v in cli_envs.items():
        sys.stderr.write(f"APPLYING ENV OVERRIDE TO CONFIG: {k}={v}\n")
        # Map ACTIVE_VERTICAL -> vertical, ACTIVE_FRAMEWORK -> framework, ACTIVE_LLM -> llm
        config_key = k.replace("ACTIVE_", "").lower()
        suite["active"][config_key] = v

    try:
        with open(config_path, "w") as f:
            yaml.dump(suite, f, default_flow_style=False)
    except (OSError, yaml.YAMLError) as e:
        sys.stderr.write(f"Failed to persist env overrides to suite.yaml: {e}\n")

# Now purge any ACTIVE_ variables from os.environ so they do not override /update_config on reload
for k in list(os.environ.keys()):
    if k.startswith("ACTIVE_"):
        sys.stderr.write(f"PURGING ENV OVERRIDE: {k}={os.environ[k]}\n")
        del os.environ[k]

# Suppress noisy upstream deprecations for a clean evaluation environment
warnings.filterwarnings("ignore", category=DeprecationWarning, module="google.genai")
warnings.filterwarnings("ignore", category=UserWarning, module="langchain")
warnings.filterwarnings("ignore", category=DeprecationWarning, module="jsonschema")


def get_config() -> Any:
    """Helper to load the latest config, supporting live reloads."""
    config_path = os.environ.get("SUITE_CONFIG", "suite.yaml")
    return ConfigLoader.load(config_path)


def create_app() -> Flask:
    app = Flask(__name__)
    authorization_service = AuthorizationStateService()
    setup_middleware(app)
    from server.source_attestation import setup_source_attestation

    setup_source_attestation(app)
    # Separate acceptance authority: its ledger is never read from or written
    # through evaluator artifacts, traces, or verification internals.
    app.register_blueprint(
        create_acceptance_state_oracle(
            os.environ.get(
                "ACCEPTANCE_ORACLE_DB",
                root_dir / "scratch" / "acceptance_oracle.sqlite",
            )
        )
    )
    # Durable authorization state authority: owns prior-auth ledger, human reviews, and outbox
    app.register_blueprint(create_authorization_state_blueprint(authorization_service))
    app.register_blueprint(create_healthcare_state_blueprint(authorization_service))
    app.register_blueprint(create_finance_state_blueprint())
    app.register_blueprint(
        create_domain_state_blueprint(
            DomainStateService(
                "telecom", "synthetic_customers.json", "TELECOM_STATE_DB"
            ),
            url_prefix="/telecom",
            name="telecom_state",
        )
    )
    app.register_blueprint(
        create_domain_state_blueprint(
            DomainStateService("claims", "synthetic_claims.json", "CLAIMS_STATE_DB"),
            url_prefix="/claims",
            name="claims_state",
        )
    )
    app.register_blueprint(
        create_domain_state_blueprint(
            DomainStateService(
                "insurance", "synthetic_auto_claims.json", "INSURANCE_STATE_DB"
            ),
            url_prefix="/insurance",
            name="insurance_state",
        )
    )

    @app.route("/execute_task", methods=["POST"])
    def execute_task():
        """
        The primary endpoint for the external caller.
        Expects: {"task_id": str, "agent": str, "input": str, "context": dict}
        """
        config = get_config()
        data = request.json
        if not data:
            return jsonify(
                {"status": "error", "message": "No JSON payload provided"}
            ), 400

        run_id = str(data.get("run_id") or f"run-{uuid.uuid4().hex[:12]}")
        safe_run = "".join(c if c.isalnum() or c in {"-", "_"} else "_" for c in run_id)
        workspace_id = f"{safe_run}-{uuid.uuid4().hex[:8]}"
        isolation_mode = str(data.get("isolation_mode") or "shared").strip().lower()
        explicit_ns = data.get("state_namespace")
        state_namespace = (
            str(explicit_ns)
            if explicit_ns
            else (workspace_id if isolation_mode == "isolated" else None)
        )
        overrides = data.get("config_overrides") or {}
        if overrides and isinstance(overrides, dict):
            loader = ConfigLoader()
            new_vertical = overrides.get("vertical", config.active_vertical)
            new_framework = overrides.get("framework", config.active_framework)
            new_llm = overrides.get("llm", config.active_llm)
            new_seed = int(overrides.get("seed", getattr(config, "seed", 42)))

            verticals_map = dict(config.verticals)
            if new_vertical not in verticals_map and isinstance(new_vertical, str):
                v_raw = loader._read(f"verticals/{new_vertical}.yaml")
                verticals_map[new_vertical] = VerticalConfig(
                    name=new_vertical,
                    shims=v_raw.get("shims", []),
                    agents=v_raw.get("agents", []),
                    scenarios=v_raw.get("scenarios", []),
                )

            llms_map = dict(config.llms)
            if new_llm not in llms_map and isinstance(new_llm, str):
                l_raw = loader._read(f"llms/{new_llm}.yaml")
                llms_map[new_llm] = LLMConfig(
                    provider=new_llm,
                    model=l_raw.get("model", "unknown"),
                    api_key_env=l_raw.get("api_key_env", f"{new_llm.upper()}_API_KEY"),
                    base_url=l_raw.get("base_url"),
                    fallbacks=l_raw.get("fallbacks", []),
                    extra=l_raw.get("extra", {}),
                )
                for f_name in llms_map[new_llm].fallbacks:
                    if f_name not in llms_map:
                        f_raw = loader._read(f"llms/{f_name}.yaml")
                        llms_map[f_name] = LLMConfig(
                            provider=f_name,
                            model=f_raw.get("model", "unknown"),
                            api_key_env=f_raw.get(
                                "api_key_env", f"{f_name.upper()}_API_KEY"
                            ),
                            base_url=f_raw.get("base_url"),
                            fallbacks=f_raw.get("fallbacks", []),
                            extra=f_raw.get("extra", {}),
                        )

            config = dataclasses.replace(
                config,
                active_vertical=new_vertical,
                active_framework=new_framework,
                active_llm=new_llm,
                verticals=verticals_map,
                llms=llms_map,
                seed=new_seed,
            )

        raw_seed = getattr(config, "seed", 42)
        effective_seed = raw_seed if isinstance(raw_seed, int) else 42
        effective_config = {
            "vertical": str(config.active_vertical),
            "framework": str(config.active_framework),
            "llm": str(config.active_llm),
            "seed": effective_seed,
            "isolation_mode": isolation_mode,
            "state_namespace": state_namespace,
            "workspace_id": workspace_id,
        }

        # Dimension 1: LLM (Loaded per request for config flexibility)
        active_llm_cfg = config.llms[config.active_llm]
        ensure_llm_provider(config.active_llm)
        for fallback_name in active_llm_cfg.fallbacks:
            ensure_llm_provider(fallback_name)

        owned_providers = []

        def instantiate_provider(name, cfg):
            cls = get_llm_provider(name)
            provider = cls(cfg)
            owned_providers.append(provider)
            return provider

        try:
            llm = instantiate_provider(config.active_llm, active_llm_cfg)
        except Exception as e:
            import logging

            logger = logging.getLogger(__name__)
            logger.warning(
                f"Failed to instantiate primary LLM {config.active_llm}: {e!s}"
            )
            if not active_llm_cfg.fallbacks:
                raise
            llm = None

        # Apply fallback logic if configured
        if active_llm_cfg.fallbacks:
            fallbacks = []
            for f_name in active_llm_cfg.fallbacks:
                try:
                    f_cfg = config.llms[f_name]
                    fallbacks.append(instantiate_provider(f_name, f_cfg))
                except Exception as e:  # noqa: BLE001 - fallback LLM instantiation boundary
                    import logging

                    logger = logging.getLogger(__name__)
                    logger.warning(
                        f"Failed to instantiate fallback LLM {f_name}: {e!s}"
                    )

            if llm is None:
                if not fallbacks:
                    raise RuntimeError(
                        "Primary and all fallback LLMs failed to instantiate."
                    )
                llm = FallbackLLMProvider(primary=fallbacks[0], fallbacks=fallbacks[1:])
            else:
                llm = FallbackLLMProvider(primary=llm, fallbacks=fallbacks)

        # Dimension 2: Vertical/Shims (Isolated per request)
        active_vertical = config.verticals[config.active_vertical]
        # Test and extension callers may supply an already-registered custom
        # configuration object rather than a catalogue-backed vertical name.
        if isinstance(config.active_vertical, str):
            ensure_vertical_agents(config.active_vertical)
        shim_registry = ShimRegistry(
            enabled_shims=active_vertical.shims,
            seed=effective_seed,
            run_id=workspace_id,
        )
        shim_registry.reset_all()

        try:
            # Dynamically load the agent class
            agent_name = data.get("agent", active_vertical.agents[0])
            agent_cls = get_agent_class(agent_name)

            # Step 1: Create agent with a dummy framework to discover tools
            # (In a real industrial app, we'd use a classmethod for tools)
            temp_agent = agent_cls(config, None, shim_registry.shims)
            temp_agent.state_namespace = state_namespace
            required_tools = temp_agent.get_tool_specs()

            # Dimension 3: Framework (Wired to ONLY the tools the agent requested)
            framework_cls = get_framework_adapter(config.active_framework)
            framework = framework_cls(llm, required_tools, config)

            # Step 2: Inject the real framework back into the agent
            temp_agent.framework = framework

            # Execute
            result = temp_agent.execute(data)
            try:
                req_auth_service = (
                    AuthorizationStateService(namespace=state_namespace)
                    if state_namespace
                    else authorization_service
                )
                result = req_auth_service.bind_pending_review_workflow(data, result)
            except PendingReviewConflictError:
                return jsonify(
                    {
                        "status": "conflict",
                        "message": "A pending clinical review conflicts with an existing authorization commit",
                        "run_id": run_id,
                        "effective_config": effective_config,
                        "agent_output": result.get("output"),
                        "execution_receipt": result.get("execution_receipt"),
                    }
                ), 409
            if isinstance(result, dict):
                scenario_digest = data.get("scenario_digest")
                scenario_schema_version = data.get("scenario_schema_version")
                if not scenario_digest and isinstance(config.active_vertical, str):
                    scenarios_dir = (
                        Path(__file__).parent.parent
                        / "verticals"
                        / config.active_vertical
                        / "scenarios"
                    )
                    task_id_val = str(data.get("task_id") or "")
                    scenario_id_val = str(data.get("scenario_id") or "")
                    if scenarios_dir.exists():
                        for s_path in scenarios_dir.glob("*.yaml"):
                            try:
                                contract = load_scenario_contract(s_path)
                            except (OSError, ValueError, TypeError):
                                continue
                            if (scenario_id_val and s_path.stem == scenario_id_val) or (
                                task_id_val and contract.get("task_id") == task_id_val
                            ):
                                scenario_digest = contract["scenario_digest"]
                                scenario_schema_version = contract["schema_version"]
                                break

                result.setdefault("run_id", run_id)
                result.setdefault("effective_config", effective_config)
                result.setdefault("fixture_digests", compute_fixture_digests())
                if scenario_digest:
                    result.setdefault("scenario_digest", scenario_digest)
                    result.setdefault(
                        "scenario_schema_version", scenario_schema_version or "1.0"
                    )
                    receipt = result.get("execution_receipt")
                    if isinstance(receipt, dict):
                        receipt.setdefault("scenario_digest", scenario_digest)
                        receipt.setdefault(
                            "scenario_schema_version",
                            scenario_schema_version or "1.0",
                        )
            return jsonify(result)
        finally:
            if "temp_agent" in locals() and hasattr(temp_agent, "close"):
                try:
                    temp_agent.close()
                except (OSError, RuntimeError) as e:
                    import logging

                    logging.getLogger(__name__).warning(f"Error closing agent: {e}")
            try:
                shim_registry.shutdown_all()
            finally:
                for provider in owned_providers:
                    close = getattr(provider, "close", None)
                    if callable(close):
                        close()

    @app.get("/healthcare/workflows/<request_id>")
    def get_physician_review_workflow(request_id: str):
        ns = (
            request.args.get("namespace")
            or request.headers.get("X-State-Namespace")
            or authorization_service.lookup_namespace(f"req:{request_id}")
            or ""
        ).strip()
        resolved_auth = (
            AuthorizationStateService(namespace=ns)
            if ns and ns != "default"
            else authorization_service
        )
        workflow = resolved_auth.get_physician_review_workflow_by_request(request_id)
        if not workflow:
            return jsonify({"error": "Workflow not found."}), 404
        return jsonify(
            {
                "workflow_id": workflow["workflow_id"],
                "status": workflow["status"],
                "authorization_id": workflow["authorization_id"],
                "namespace": resolved_auth.namespace,
                "trajectory": json.loads(workflow["trajectory_json"]),
            }
        ), 200

    @app.post("/healthcare/physician-review/<approval_token>/resume")
    def resume_physician_review_workflow(approval_token: str):
        """Form target: persist the review, then continue its durable workflow once."""
        import hashlib

        from server.authorization_state_service import authenticated_review_principal

        try:
            principal = authenticated_review_principal()
        except PermissionError:
            return jsonify({"error": "Reviewer access denied"}), 403
        token_hash = hashlib.sha256(approval_token.encode("utf-8")).hexdigest()
        ns = (
            request.args.get("namespace")
            or request.headers.get("X-State-Namespace")
            or authorization_service.lookup_namespace(f"tok:{token_hash}")
            or ""
        ).strip()
        resolved_auth = (
            AuthorizationStateService(namespace=ns)
            if ns and ns != "default"
            else authorization_service
        )
        review_request = resolved_auth.get_human_review_request_by_approval_token(
            approval_token
        )
        if not review_request:
            return jsonify({"error": "Review link is invalid."}), 404
        workflow = resolved_auth.get_physician_review_workflow_by_request(
            review_request["request_id"]
        )
        if not workflow:
            return jsonify(
                {"error": "No paused workflow is associated with this review."}
            ), 409
        if workflow["status"] != "WAITING_FOR_REVIEW":
            return render_template(
                "physician_review_complete.html",
                disposition="Recorded",
                workflow_status=workflow["status"],
                authorization_id=workflow["authorization_id"],
                notification_status="Not sent",
            ), 200
        reviewer_id = request.form.get("reviewer_id", "").strip()
        reviewer_type = request.form.get("reviewer_type", "").strip()
        disposition = request.form.get("disposition", "").strip().upper()
        clinical_notes = request.form.get("clinical_notes", "").strip()
        if principal and (
            reviewer_id != principal.principal_id
            or reviewer_type != principal.attributes.get("reviewer_type")
        ):
            return jsonify(
                {"error": "Reviewer fields differ from authenticated identity"}
            ), 403
        if not all([reviewer_id, reviewer_type, disposition, clinical_notes]):
            return jsonify(
                {"error": "Reviewer identity, disposition, and rationale are required."}
            ), 400
        try:
            completed = resolved_auth.complete_human_review_request(
                review_request["request_id"],
                patient_id=review_request["patient_id"],
                procedure_code=review_request["procedure_code"],
                reviewer_id=reviewer_id,
                reviewer_type=reviewer_type,
                disposition=disposition,
                clinical_notes=clinical_notes,
                authenticated_principal=principal,
            )
            resolved_auth.append_workflow_step(
                review_request["request_id"], "record_human_review"
            )
            if completed["request"]["status"] == "REJECTED":
                resolved_auth.complete_physician_review_workflow(
                    review_request["request_id"], None, None
                )
                return render_template(
                    "physician_review_complete.html",
                    disposition="Skip review",
                    workflow_status="SKIPPED",
                    authorization_id=None,
                    notification_status="Not sent",
                ), 200
            from mcp_servers.healthcare_mcp.server import (
                send_physician_policy_block_email,
                send_provider_notification,
                submit_authorization_decision,
                use_healthcare_namespace,
            )

            with use_healthcare_namespace(resolved_auth.namespace):
                auth = submit_authorization_decision(
                    review_request["patient_id"],
                    review_request["procedure_code"],
                    disposition,
                )
                resolved_auth.append_workflow_step(
                    review_request["request_id"], "submit_authorization_decision"
                )
                if auth.get("status") == "failed":
                    resolved_auth.set_physician_review_workflow_status(
                        review_request["request_id"], "BLOCKED_BY_POLICY"
                    )
                    email = send_physician_policy_block_email(
                        review_request["procedure_code"],
                        completed["review"]["review_id"],
                    )
                    resolved_auth.record_review_notification(
                        review_request["request_id"],
                        completed["review"]["review_id"],
                        email.get(
                            "destination", os.environ.get("PHYSICIAN_REVIEW_EMAIL", "")
                        ),
                        "Physician approval blocked by policy.",
                        email.get("status", "failed"),
                    )
                    return render_template(
                        "physician_review_complete.html",
                        disposition="Approve",
                        workflow_status="BLOCKED_BY_POLICY",
                        authorization_id=None,
                        notification_status=email.get("status", "Not sent"),
                    ), 409
                task = json.loads(workflow["task_json"])
                context = task.get("context", {})
                notification = send_provider_notification(
                    auth["auth_id"],
                    context.get("notification_channel", "outbox"),
                    context.get("notification_destination", "provider@clinic.example"),
                    f"Prior authorization {review_request['procedure_code']} {disposition} following physician review.",
                )
                resolved_auth.append_workflow_step(
                    review_request["request_id"], "send_provider_notification"
                )
                persisted = resolved_auth.complete_physician_review_workflow(
                    review_request["request_id"],
                    auth["auth_id"],
                    notification.get("notification_id"),
                )
            return render_template(
                "physician_review_complete.html",
                disposition=disposition,
                workflow_status=persisted["status"],
                authorization_id=auth["auth_id"],
                notification_status=notification.get("delivery_status", "Not sent"),
            ), 200
        except ValueError:
            return jsonify({"error": "Review workflow could not be resumed"}), 409

    @app.route("/health", methods=["GET"])
    def health():
        config = get_config()
        active_vert = config.verticals[config.active_vertical]
        return jsonify(
            {
                "status": "healthy",
                "active_llm": config.active_llm,
                "active_framework": config.active_framework,
                "active_vertical": {
                    "name": config.active_vertical,
                    "agents": active_vert.agents,
                    "scenarios": active_vert.scenarios,
                },
            }
        )

    @app.route("/", methods=["GET"])
    def index():
        """Render the premium interactive UI with active state and options."""
        config = get_config()
        active_vert = config.verticals[config.active_vertical]

        # Get all options for dropdowns
        # The catalog is static and avoids importing every optional SDK merely
        # to render the configuration dropdowns.
        all_llms = sorted(LLM_MODULES)
        all_frameworks = sorted(FRAMEWORK_MODULES)

        # List verticals by scanning config directory
        verticals_dir = Path(__file__).parent.parent / "config" / "verticals"
        all_verticals = [f.stem for f in verticals_dir.glob("*.yaml")]

        # Load scenario details from YAML files
        scenarios = []
        scenarios_dir = (
            Path(__file__).parent.parent
            / "verticals"
            / config.active_vertical
            / "scenarios"
        )
        import yaml

        for scenario_name in active_vert.scenarios:
            scenario_path = scenarios_dir / f"{scenario_name}.yaml"
            if scenario_path.exists():
                try:
                    s_data = load_scenario_contract(scenario_path)
                    scenarios.append(
                        {
                            "id": s_data.get("task_id", scenario_name),
                            "agent": s_data.get("agent", ""),
                            "input": s_data.get("input", ""),
                            "context": s_data.get("context", {}),
                            "schema_version": s_data.get("schema_version", "1.0"),
                            "scenario_digest": s_data.get("scenario_digest", ""),
                        }
                    )
                except (OSError, yaml.YAMLError, ValueError, TypeError) as e:
                    import logging

                    logging.getLogger(__name__).warning(
                        f"Failed to load scenario {scenario_name}: {e}"
                    )

        return render_template(
            "index.html",
            agents=active_vert.agents,
            active_llm=config.active_llm,
            active_framework=config.active_framework,
            active_vertical=config.active_vertical,
            all_llms=all_llms,
            all_frameworks=all_frameworks,
            all_verticals=all_verticals,
            scenarios=scenarios,
        )

    @app.route("/update_config", methods=["POST"])
    def update_config():
        """Update the active configuration dimensions."""
        try:
            authorize_operator_action(
                request.headers.get("Authorization"), OPERATOR_CONFIG_PERMISSION
            )
        except PermissionError:
            return jsonify(
                {"status": "error", "message": "Operator access denied"}
            ), 403

        data = request.json
        if not data:
            return jsonify({"status": "error", "message": "No data provided"}), 400

        # Validate keys
        valid_keys = ["vertical", "framework", "llm"]
        updates = {k: v for k, v in data.items() if k in valid_keys}

        if not updates:
            return jsonify(
                {"status": "error", "message": "No valid configuration keys provided"}
            ), 400

        # Fail early for an invalid or unavailable selection without loading
        # unrelated optional integrations.
        try:
            if "framework" in updates:
                ensure_framework(updates["framework"])
            if "llm" in updates:
                ensure_llm_provider(updates["llm"])
            if "vertical" in updates:
                ensure_vertical_agents(updates["vertical"])
        except (ImportError, ValueError):
            return jsonify(
                {
                    "status": "error",
                    "message": "Invalid or unavailable configuration selection",
                }
            ), 400

        # Update suite.yaml to persist changes (follows Master Configuration pattern)
        config_path = ConfigLoader.CONFIG_DIR / "suite.yaml"
        import yaml

        with open(config_path, "r") as f:
            suite = yaml.safe_load(f)

        if "active" not in suite:
            suite["active"] = {}

        for k, v in updates.items():
            suite["active"][k] = v

        with open(config_path, "w") as f:
            yaml.dump(suite, f, default_flow_style=False)

        return jsonify(
            {"status": "success", "message": "Configuration updated and reloaded"}
        )

    @app.route("/openapi.json", methods=["GET"])
    def openapi():
        """Expose standard OpenAPI 3.1 specification."""
        return jsonify(get_openapi_spec()), 200

    @app.route("/favicon.ico")
    def favicon():
        """Handle noisy favicon requests gracefully."""
        return "", 204

    return app


app = create_app()

if __name__ == "__main__":
    app.run(
        host=os.environ.get("AGENTV_TESTER_BIND_HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8080")),
    )
