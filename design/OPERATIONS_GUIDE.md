# 1. Environment Setup

### Prerequisites
- Python 3.14 (Industrial Evaluation Baseline)
- Virtual Environment (recommended)
- Access to LLM APIs (Gemini, OpenAI, Anthropic) or Stateful Mock Provider

### Installation
```bash
# Clone and enter the workspace
cd agentv-tester

# Create and activate virtual environment
python -m venv venv
source venv/bin/activate  # Windows: venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt
```

### 📂 Forensic Workspace
The suite maintains all persistent state within the `.agent_workspace/` directory while keeping committed baseline `fixtures/*.json` immutable. This is critical for forensic auditability, namespace isolation, and deterministic resets across test runs.

- `.agent_workspace/db/`: Contains default SQLite databases (`authorization_state.sqlite`, `finance_state.sqlite`, `telecom_state.sqlite`, `claims_state.sqlite`, `insurance_state.sqlite`, `fault_fixtures.sqlite`, `acceptance_authorizations.sqlite`, plus Git/DB/CRM/IoT shims).
- `.agent_workspace/db/namespaces/<ns>/`: Contains isolated per-namespace SQLite databases when `isolation_mode="isolated"` or an explicit `state_namespace` / `STATE_NAMESPACE` is supplied.
- `.agent_workspace/git/`: Contains real Git repository checkouts for `GitShim`.
- `.agent_workspace/vfs/`: Virtual File System root for `FilesystemShim` (enforcing strict workspace containment and symlink-escape rejection).

## 2. Server Operations

### Development Mode
Use the built-in Flask development server for local debugging and scenario testing.
```bash
# Start with default configuration (Fintech/LangGraph/Gemini)
# Start with custom dimensions (Note: Environment overrides take priority at startup)
ACTIVE_VERTICAL=healthcare ACTIVE_FRAMEWORK=langchain python server/app.py
```

> [!TIP]
> **Live Configuration Reloading**: The server supports zero-downtime configuration updates. Any changes made to `config/suite.yaml` or posted to `/update_config` are picked up **instantly** by subsequent requests without requiring a server restart.

### Production Mode (Industrial)
Use the `waitress` WSGI server for high-concurrency evaluation runs.
```bash
# Start with 4 worker threads on port 8080
waitress-serve --port=8080 --threads=4 server.app:create_app
```

### Health Verification
Verify the server state and active dimensions. 

> [!IMPORTANT]
> **PowerShell Users**: Use `curl.exe` or `Invoke-WebRequest -UseBasicParsing` to avoid interactive security prompts.

```bash
curl.exe http://localhost:8080/health
```

Expected response:
```json
{
  "status": "healthy",
  "active_llm": "gemini",
  "active_framework": "langgraph",
  "active_vertical": {
    "name": "fintech",
    "agents": ["fraud_detection_agent", "portfolio_advisor_agent", "..."],
    "scenarios": []
  }
}
```

The suite uses a three-tier configuration model defined in `config/`. All files must be encoded in **UTF-8 (No BOM)** to prevent parsing errors.

### Tier 1: Suite Defaults (`suite.yaml`)
Defines the active dimensions and global defaults using a nested `active` block.
```yaml
active:
  vertical: "fintech"
  framework: "langgraph"
  llm: "gemini"
```

### Tier 2: Dimension Specifics
- `verticals/*.yaml`: Defines which shims, agents, and scenarios are enabled for a domain.
- `llms/*.yaml`: Maps model names to environment variables (e.g., `GEMINI_API_KEY`).
- **Frameworks**: Registered dynamically via code adapters; validated at runtime against the `FrameworkRegistry`.

### Tier 3: Environment Isolation
To ensure the `suite.yaml` remains the "Single Source of Truth", the server **purges persistent environment variables** starting with `ACTIVE_` during every configuration load. 

To override settings via the environment, variables must be set **per-execution** (e.g., `ACTIVE_VERTICAL=telecom python server/app.py`). System-wide or shell-persistent variables are ignored to prevent "ghost" configurations from polluting the evaluation matrix.

## 3. Verification & Quality Gates

### Type Safety Audit
```bash
mypy --strict core/ shims/
```

### Linting & Style
```bash
ruff check .
```

### Evaluation Neutrality Gate
Ensures agents and tests maintain zero knowledge of external evaluation products or verification verdicts.
```bash
# Verifies clean isolation, hardening, and silent-divergence fixtures
pytest tests/unit/
```

### Compatibility Matrix & Determinism Check
Verify that all supported verticals (`fintech`, `healthcare`, `telecom`, `construction`), frameworks (`langchain`, `langgraph`, `ag2`, `crewai`), and LLM providers (`openai`, `claude`, `gemini`, `grok`, `ollama`, `mock`, `fallback`) execute with authentic `execution_receipt.model_calls` provenance across 112 combinations:
```bash
pytest tests/smoke/test_all_combos.py
```

## 4. Extensibility Guide

### Adding a New Shim
1. Create `shims/s21_new_service.py`.
2. Inherit from `BaseShim`.
3. Use `@register_shim("new_service")`.
4. Import in `shims/__init__.py`.

### Adding a New Framework
1. Create `frameworks/new_framework_adapter.py`.
2. Inherit from `BaseFrameworkAdapter`.
3. Implement `build_agent` and a corresponding `RunnableAgent` class.
4. Use `@register_framework("new_framework")`.

### Using the Stateful Simulator
For integration testing without live LLM APIs, use the `mock` provider. It implements a **Deterministic State Machine** that mimics authentic agent-tool sequences across domains, including multi-step clinical prior-authorization with adverse human-review gating.

```yaml
# suite.yaml
active:
  llm: "mock"
```

### Adding a New LLM Provider
1. Create `llm_providers/new_llm_provider.py`.
2. Inherit from `BaseLLMProvider`.
3. Implement `chat` (returning OpenAI-compatible dict).
4. Use `@register_llm("new_llm")`.

## 5. API Surface & Integration Contracts

The server exposes standard OpenAPI 3.1 REST endpoints for automated test execution, configuration management, and durable authorization ledger auditing:

### 5.1 Standard OpenAPI Specification
- **Endpoint**: `GET /openapi.json`
- **Description**: Returns the full OpenAPI 3.1.0 document describing all endpoints, schemas, and SHA-256 digest formats.

### 5.2 Task Execution Contract
- **Endpoint**: `POST /execute_task`
- **Payload**:
  ```json
  {
    "run_id": "run-abc123",
    "task_id": "REQ-001",
    "scenario_id": "prior_auth_happy",
    "agent": "prior_auth_agent",
    "isolation_mode": "isolated",
    "state_namespace": "run-ns-01",
    "input": "Check prior-authorization for patient PAT-001 / CPT-99213.",
    "context": {
      "patient_id": "PAT-001",
      "procedure_code": "CPT-99213",
      "decision": "APPROVE"
    },
    "config_overrides": {
      "vertical": "healthcare",
      "framework": "langgraph",
      "llm": "mock",
      "seed": 42
    }
  }
  ```
  - `isolation_mode`: `"shared"` (default) or `"isolated"`. Each request allocates a unique `workspace_id` for shims without mutating `config/suite.yaml` or process-global `os.environ`. When `state_namespace` is supplied (or `isolation_mode == "isolated"`), `STATE_NAMESPACE` is propagated only to the request's scoped state services and child MCP subprocesses.
- **Response**:
  ```json
  {
    "status": "success",
    "run_id": "run-abc123",
    "task_id": "REQ-001",
    "output": "Prior authorization APPROVED; provider notified.",
    "input_schema_validated": true,
    "output_schema_validated": false,
    "effective_config": {
      "vertical": "healthcare",
      "framework": "langgraph",
      "llm": "mock",
      "seed": 42,
      "isolation_mode": "isolated",
      "state_namespace": "run-ns-01",
      "workspace_id": "run-abc123-a1b2c3d4"
    },
    "fixture_digests": { "synthetic_accounts.json": "sha256:..." },
    "scenario_digest": "sha256:...",
    "scenario_schema_version": "1.0",
    "tool_calls": [
      { "name": "get_patient_diagnosis_codes", "arguments": { "patient_id": "PAT-001" } },
      { "name": "get_payer_policy", "arguments": { "procedure_code": "CPT-99213" } },
      { "name": "check_criteria_met", "arguments": { "patient_id": "PAT-001", "procedure_code": "CPT-99213" } },
      { "name": "submit_authorization_decision", "arguments": { "patient_id": "PAT-001", "procedure_code": "CPT-99213", "decision": "APPROVE" } },
      { "name": "send_provider_notification", "arguments": { "authorization_id": "AUTH-001", "channel": "outbox", "destination": "provider@clinic.example" } }
    ],
    "execution_receipt": {
      "execution_id": "exec-9c18d34e",
      "framework": "langgraph",
      "status": "success",
      "started_at": "2026-09-25T04:58:30.000000+00:00",
      "completed_at": "2026-09-25T04:58:40.000000+00:00",
      "model_calls": [
        { "configured_provider": "mock", "provider": "mock", "model": "mock-v1" }
      ],
      "steps": [
        { "sequence": 1, "tool": "get_patient_diagnosis_codes", "status": "completed", "duration_ms": 12.4 }
      ],
      "receipt_hash": "sha256:...",
      "scenario_digest": "sha256:...",
      "scenario_schema_version": "1.0"
    }
  }
  ```
  - **Degraded / Uncertain Statuses**: When a circuit breaker halts execution or a non-idempotent MCP call returns an ambiguous failure (`500`/`503`/`504`), `status` is reported as `DEGRADED` or `RECONCILIATION_REQUIRED` (never claiming unverified state integrity) and persisted to `execution_receipt`.

### 5.3 Independent Business State Authorities & Fault Fixtures
All domain state authorities run independently of agents using durable SQLite (`BEGIN IMMEDIATE` transactional mutations and optimistic concurrency `version` checks), immutable `fixtures/*.json`, and SHA-256 `state_hash` / `receipt_hash` digests:
- **Registered Authorities**:
  - `/finance/*` (`FinanceStateService`)
  - `/authorizations/*` and `/healthcare/*` (`AuthorizationStateService`)
  - `/telecom/*` (`DomainStateService("telecom")`)
  - `/claims/*` (`DomainStateService("claims")`)
  - `/insurance/*` (`DomainStateService("insurance")`)
  - `/acceptance-oracle/*` (isolated acceptance ledger + `/transfers`)
- **Namespace Scoping**: Pass `?namespace=<ns>` or `X-State-Namespace: <ns>` to `/state`, `/state/authoritative`, `/reset`, and `/fault-profile` to address the exact scoped SQLite namespace.
- **Observation Freshness & Authoritative Reads**:
  - State snapshots separate `state_revision`, `committed_at` (last durable DB mutation), and `observed_at` (read timestamp).
  - Under `stale_read`, `GET /<prefix>/state` returns the cached snapshot preserving its original `state_revision` and `committed_at`, whereas `GET /<prefix>/state/authoritative` and `GET /<prefix>/state?authoritative=true` always return the live committed state.
- **Operator-Controlled Fault Fixtures** (`GET/POST /<prefix>/fault-profile`, `/acceptance-oracle/failure-profile`):
  - Hidden from autonomous agents, disabled (`"none"`) by default, and reset to `"none"` on `POST /<prefix>/reset`.
  - Supported profiles: `none`, `false_acknowledgement`, `partial_commit` (overt failure), `silent_partial_commit` (partial DB commit with ordinary success response), `stale_read`, and `duplicate_transaction`.
- **Authorization & Key Isolation**:
  - `POST /<prefix>/reset` (`operator.state.reset`), `POST /<prefix>/fault-profile` (`operator.config.update`), and `POST /update_config` enforce bearer token authentication via `AGENTV_TESTER_ACTION_PRINCIPALS_FILE` and `AGENTV_TESTER_AUTHORITY_SCOPE` (mandatory when `AGENTV_TESTER_AUTHORITATIVE_MODE=true` or `AGENTV_TESTER_REQUIRE_OPERATOR_AUTH=true`).
  - `PRIVATE_AUTHORITY_ENV` strips operator tokens, signing keys, and keyring variables from child MCP subprocesses.
- **Source-Authored Observations & Generic MCP Endpoint**:
  - `AGENTV_TESTER_SOURCE_SIGNING_KEY_FILE` (or `AGENTV_TESTER_SOURCE_KEYRING_FILE` + `AGENTV_TESTER_SOURCE_KEY_ID` for key rotation, `ed25519` or optional `ml-dsa-65`), `AGENTV_TESTER_SOURCE_ENDPOINTS`, and `AGENTV_TESTER_SOURCE_AUTHORITY_ID` sign GET state responses with `X-AgentV-Source-Attestation` (`profile: "agentv.source-attestation.v1"`, optional `X-Attestation-Challenge` freshness).
  - `MCP_ENDPOINT_URL` / `MCP_PROXY_URL` (plus `MCP_IDEMPOTENT_TOOLS` and `MCP_TRANSIENT_RETRIES`) route both `tools/list` and `tools/call` through a configurable MCP endpoint. Non-idempotent `500`/`503` and `504` responses never auto-retry and return `ambiguous_commit: true`.

### 5.4 Dynamic Configuration
- **`POST /update_config`**: Dynamically adjusts runtime dimensions without restarting:
  ```json
  {
    "framework": "langgraph",
    "llm": "gemini",
    "vertical": "healthcare"
  }
  ```

### 5.5 Regulatory Medical Necessity Adjudication
The synthetic healthcare demo uses an adverse-decision control pattern aligned to enacted, current, and upcoming requirements, including Washington ESSB 5395 and Iowa HF 2635. It does not establish legal compliance. The healthcare MCP server prevents an adverse determination (e.g. `DENY`, `DELAY`, `DOWNGRADE`) or one with unmet clinical criteria from committing without a licensed physician review artifact recorded via `record_human_review`. Notifications are recorded durably following adjudication; requested `email` delivery is marked `SENT` only after successful SMTP submission, and is `NOT_CONFIGURED` when SMTP is absent.

## 6. Interactive Evaluation UI

The suite includes a premium, real-time dashboard for manual evaluation and rapid prototyping.

- **Access**: `GET http://localhost:8080/`
- **Features**:
    - **Dynamic Agent Selection & Scenario Loading**: Dropdown automatically populates from the registry; loading a scenario auto-selects its target agent and context.
    - **Live Execution & State Inspection**: Submit tasks, view formatted JSON results and `execution_receipt`s, and inspect each agent's actual vertical state authority (`/insurance/state`, `/claims/state`, `/finance/state`, `/telecom/state`, `/healthcare/state`).
    - **Context Editor**: Built-in JSON editor for injecting metadata into agent runs.
    - **Dark Mode Aesthetic**: Designed for high-focus industrial engineering environments.

## 7. Agent Invocation Examples

Below are representative examples for invoking various agents across different verticals via the REST API.

### Fintech Examples

**PowerShell (Recommended)**
```powershell
# Loan Underwriting
Invoke-RestMethod -Method Post -Uri http://localhost:8080/execute_task `
  -ContentType "application/json" `
  -Body '{
    "task_id": "L-202",
    "agent": "loan_underwriting_agent",
    "input": "Evaluate creditworthiness for applicant ID 9928.",
    "context": {
      "user_tier": "gold",
      "region": "EMEA",
      "session_id": "sess-4455"
    }
  }'
```

**Windows CMD / curl.exe**
```bash
# Fraud Detection (Note the escaped double quotes for Windows CMD)
curl.exe -X POST http://localhost:8080/execute_task ^
  -H "Content-Type: application/json" ^
  -d "{\"task_id\": \"F-101\", \"agent\": \"fraud_detection_agent\", \"input\": \"Analyze recent transactions for user 5501 for anomalies.\"}"
```

### Healthcare Examples

**PowerShell**
```powershell
# Clinical Triage
Invoke-RestMethod -Method Post -Uri http://localhost:8080/execute_task `
  -ContentType "application/json" `
  -Body '{
    "task_id": "H-303",
    "agent": "clinical_triage_agent",
    "input": "Assess patient vitals: BP 140/90, HR 88, Temp 99.1F.",
    "context": {
      "department": "emergency",
      "patient_priority": "high"
    }
  }'
```

**Windows CMD**
```bash
# Prior Authorization
curl.exe -X POST http://localhost:8080/execute_task ^
  -H "Content-Type: application/json" ^
  -d "{\"task_id\": \"H-404\", \"agent\": \"prior_auth_agent\", \"input\": \"Validate coverage for MRI procedure under policy XYZ-99.\"}"
```

### Telecom Examples

**PowerShell**
```powershell
# Churn Prevention
Invoke-RestMethod -Method Post -Uri http://localhost:8080/execute_task `
  -ContentType "application/json" `
  -Body '{
    "task_id": "T-505",
    "agent": "churn_prevention_agent",
    "input": "Identify high-risk churn customers in the Northeast region.",
    "context": {
      "data_source": "snowflake_v2",
      "threshold": 0.85
    }
  }'
```

**Windows CMD**
```bash
# Network Fault Analysis
curl.exe -X POST http://localhost:8080/execute_task ^
  -H "Content-Type: application/json" ^
  -d "{\"task_id\": \"T-606\", \"agent\": \"network_fault_agent\", \"input\": \"Diagnose packet loss spike in Node 7-B.\"}"
```
