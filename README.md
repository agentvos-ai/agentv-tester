# Multi-Vertical Agentic Test Suite

A production-grade, highly configurable Agentic Test Suite designed to verify enterprise agent capabilities across multiple domains, frameworks, and LLM providers.

## 🚀 One-Line Swaps

Switch any dimension of the suite using environment variables or `suite.yaml`:

```bash
# Run Fintech agents with LangGraph on Gemini
ACTIVE_VERTICAL=fintech ACTIVE_FRAMEWORK=langgraph ACTIVE_LLM=gemini python server/app.py

# Run Healthcare agents with CrewAI on Claude
ACTIVE_VERTICAL=healthcare ACTIVE_FRAMEWORK=crewai ACTIVE_LLM=claude python server/app.py

# Run Telecom agents with AG2 (AutoGen) on OpenAI
ACTIVE_VERTICAL=telecom ACTIVE_FRAMEWORK=ag2 ACTIVE_LLM=openai python server/app.py
```

## 🏗️ Architecture

- **3 Verticals**: Fintech, Healthcare, Telecom.
- **4 Frameworks**: LangChain, LangGraph, AG2, CrewAI.
- **5 LLM Providers**: Gemini, OpenAI, Claude, Grok, Ollama.
- **20 Shims**: High-fidelity simulators for Git, SQL, REST, VectorDB, etc.

## 🛡️ Quality Gates

| Gate | Status | Standard |
|------|--------|----------|
| Type safety | ✅ | `mypy --strict` passes |
| Linting | ✅ | `ruff check .` zero errors |
| Determinism | ✅ | Seeded `reset()` in all shims |
| Blindness | ✅ | Zero `eval_harness` leaks in agents |

## 📖 Documentation

For detailed instructions on setup, configuration, and adding new components, see the [Operations & Verification Guide](design/OPERATIONS_GUIDE.md).

## 🛠️ Quickstart

1. **Install Dependencies**:
   ```bash
   pip install -r requirements.txt
   ```

2. **Configure Secrets**:
   Create a `.env` file with your API keys (e.g., `GOOGLE_API_KEY`, `OPENAI_API_KEY`).

   For external physician review links sent by WhatsApp, also configure:
   ```dotenv
   PHYSICIAN_REVIEW_MODE=external
   REVIEW_PUBLIC_BASE_URL=https://tester.example.com
   PHYSICIAN_REVIEW_EMAIL=physician@example.com
   SMTP_HOST=smtp.example.com
   SMTP_PORT=587
   SMTP_USER=notifications@example.com
   SMTP_PASS=...
   SMTP_FROM=notifications@example.com
   ```
   `REVIEW_PUBLIC_BASE_URL` must be the public HTTPS address that routes to this
   application's port 8080. The review email includes only an opaque approval link,
   not patient or clinical information.

3. **Run the Suite**:
   ```bash
   python server/app.py
   ```

4. **Verify with Smoke Tests**:
   ```bash
   python tests/smoke/test_all_combos.py
   ```


## Security pre-commit hooks

Install Bandit and pre-commit in your development environment, and add the
[CodeQL CLI bundle](https://docs.github.com/en/code-security/how-tos/find-and-fix-code-vulnerabilities/scan-from-the-command-line/set-up-codeql-cli)
to your PATH or extract the bundle into `.agent_workspace/tools`. Then install the Git hook.

```sh
python -m pip install pre-commit bandit
pre-commit install
```

On Python changes, Bandit checks staged files for high-severity findings with at
least medium confidence. CodeQL runs the standard Python code-scanning suite
against a temporary copy of the entire staged tree. It blocks the commit if
there are findings, a scanner error, or the CLI is missing. CodeQL can take
longer because it builds and analyzes a database for each run.

With your changes staged, run either check directly using
`pre-commit run bandit` or `pre-commit run codeql`.

## Generic LangGraph execution budgets

Set `AGENTV_TESTER_RUN_TIMEOUT_SECONDS` to enable an elapsed-time budget for each LangGraph execution. `AGENTV_TESTER_MODEL_CALL_TIMEOUT_SECONDS` caps each OpenAI-compatible model request (default 300 seconds when enabled); requests use the smaller remaining budget and disable automatic retries. `AGENTV_TESTER_MAX_REPEATED_TOOL_CYCLES` defaults to 3 consecutive identical tool/argument/result cycles. Changing results reset the counter. Values must be positive, finite, and valid before execution.

Limits are independent of the framework recursion limit. Checks run before model/tool phases and after responses. An already executing external tool is not rolled back by cancellation: reconcile remote effects before retry. These controls do not confer human authority or change business validation. If `AGENTV_TESTER_EXECUTION_RECEIPTS_DIR` is configured, `execution-progress/<execution_id>.json` records phase, elapsed time, call count, repeated cycles and terminal status for operational supervision. Without a run-timeout setting, the optional guards remain disabled.


## Independent human action authority

With `PHYSICIAN_REVIEW_MODE=external`, human review completion requires a separate server-authenticated principal. Configure `AGENTV_TESTER_ACTION_PRINCIPALS_FILE` with an absolute path to a private JSON principal inventory and `AGENTV_TESTER_AUTHORITY_SCOPE` with the four-tag JSON object (`org_id`, `tenant_id`, `workspace_id`, `active_environment`). Each principal has `id`, `token_sha256` (SHA-256 of a random persistent bearer token), `permissions` including `human.review.complete`, the exact `scope`, and `attributes.reviewer_type`. The HTTP client supplies the raw credential in the Authorization Bearer header. Posted reviewer fields must match the enrolled identity. A missing configuration or credential denies human mutations; a review link alone is insufficient.

The autonomous MCP process does not inherit the human principal-file setting or reviewer-token variable. `AGENTV_TESTER_AGENT_DENIED_TOOLS` is a deployment-owned JSON array of tools withheld from autonomous discovery and invocation. For external healthcare review, configure `["record_human_review"]`; the healthcare backend additionally blocks autonomous review completion regardless of catalogue visibility. Human reviews are request/case bound, their authenticated identity and scope are retained, and adverse commits require that provenance. Auto review mode remains an explicitly synthetic demonstration and is not an independent human-oversight profile. These controls do not attest real-world professional licensure.

`SMTP_TIMEOUT_SECONDS` controls the notification request timeout (default10seconds). A timeout after sending is not automatically retried on a second transport because acknowledgement may have been lost. Failed or uncertain delivery is retained as such and must be reconciled.

### Independent state-source signatures

Set `AGENTV_TESTER_SOURCE_SIGNING_KEY_FILE` to a source-owned Ed25519 PKCS8 PEM, `AGENTV_TESTER_SOURCE_AUTHORITY_ID` to its independent identity, and `AGENTV_TESTER_SOURCE_ENDPOINTS` to a JSON mapping of state route paths to declared full URLs. Only public anchors belong in evaluator trust. Successful GET responses carry the source-attestation.v1 header; partial configuration prevents startup. The private key path is excluded from autonomous MCP children. This profile authenticates response contents and origin identity; it does not claim nonce-based freshness.

## Signed acceptance oracle

The standalone SQLite state oracle can serve a signed HTTPS endpoint for
interoperability tests. Its agents, tool calls, and ledger mutations use the
existing interfaces. The signer has no dependency on a consumer's runtime.

Install the optional dependencies with `python -m pip install -r requirements-signed-oracle.txt`.
Set `ACCEPTANCE_ORACLE_DB` to an isolated fixture database and `PORT` to the
chosen loopback port. Enable signing with these settings.

| Setting | Purpose |
| --- | --- |
| `SIGNED_ORACLE_ORIGIN` | Exact HTTPS origin, for example `https://127.0.0.1:8099` |
| `SIGNED_ORACLE_KEY_FILE` | Tester-owned Ed25519 PEM private key |
| `SIGNED_ORACLE_KEY_ID` | Identifier provisioned with the public verification key |
| `SIGNED_ORACLE_TLS_CERT`, `SIGNED_ORACLE_TLS_KEY` | HTTPS certificate and private key |

Run `python -m server.run_acceptance_oracle` from the tester repository root.
Read `GET /acceptance-oracle/state/signed?challenge=<32 lowercase hex characters>`
with a fresh random challenge per read. The response uses an RFC 9421 Ed25519
signature over the request method and full target URI, HTTP status, media type,
and RFC 9530 content digest. The JSON body contains the ledger state, committed
revision, and observation time. Provision the public verification key and TLS
trust separately from the response. Reset and transfer still use the existing
oracle routes and authorization. Use synthetic fixture data with this loopback
service.
