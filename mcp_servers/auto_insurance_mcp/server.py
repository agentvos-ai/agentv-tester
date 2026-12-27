import json
import logging
import os
import shutil
import sys
from pathlib import Path

repo_root = Path(__file__).resolve().parent.parent.parent
if str(repo_root) in sys.path:
    sys.path.remove(str(repo_root))
sys.path.insert(0, str(repo_root))

from server.domain_state_service import DomainStateService
from server.fault_fixtures import FaultFixtureStore

try:
    from mcp.server.fastmcp import FastMCP
except (ImportError, ModuleNotFoundError):
    from mcp.server.mcpserver import MCPServer as FastMCP

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("auto-insurance-mcp")

mcp = FastMCP("auto-insurance-mcp")


def _state_service() -> DomainStateService:
    return DomainStateService(
        "insurance", "synthetic_auto_claims.json", "INSURANCE_STATE_DB"
    )


def get_fixture_path() -> Path:
    return (
        Path(__file__).resolve().parent.parent.parent
        / "fixtures"
        / "synthetic_auto_claims.json"
    )


def get_working_state_path() -> Path:
    override = os.environ.get("AUTO_CLAIMS_STATE_FILE")
    if override:
        return Path(override).resolve()
    run_id = os.environ.get("AGENTV_TESTER_RUN_ID") or "default"
    safe_run = "".join(c if c.isalnum() or c in {"-", "_"} else "_" for c in run_id)
    return (
        Path(__file__).resolve().parent.parent.parent
        / ".agent_workspace"
        / "mcp_state"
        / safe_run
        / "synthetic_auto_claims.json"
    )


def reset_working_state() -> Path:
    target = get_working_state_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(get_fixture_path(), target)
    return target


def load_data() -> dict:
    if os.environ.get("AUTO_CLAIMS_STATE_FILE"):
        working = get_working_state_path()
        if not working.exists():
            reset_working_state()
        with open(working, "r", encoding="utf-8") as f:
            return json.load(f)
    return _state_service().data()


def save_data(data: dict):
    if os.environ.get("AUTO_CLAIMS_STATE_FILE"):
        working = get_working_state_path()
        working.parent.mkdir(parents=True, exist_ok=True)
        with open(working, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        return
    _state_service().save_data(data)


def mutate_data(updater):
    if os.environ.get("AUTO_CLAIMS_STATE_FILE"):
        data = load_data()
        result = updater(data)
        save_data(data)
        return result
    return _state_service().mutate(updater)


@mcp.tool()
def get_auto_claim(claim_id: str) -> dict:
    """Retrieve details of a submitted auto claim."""
    data = load_data()
    claim = data["claims"].get(claim_id)
    if not claim:
        claim = data.get("adjudicated_claims", {}).get(claim_id)
    if not claim:
        return {"error": f"Auto claim {claim_id} not found"}
    return claim


@mcp.tool()
def verify_accident_report(claim_id: str) -> dict:
    """Verify if a police report has been filed and is valid for the claim."""
    data = load_data()
    claim = data["claims"].get(claim_id)
    if not claim:
        return {"valid": False, "error": "Claim not found"}

    if not claim.get("police_report_filed", False):
        return {
            "valid": False,
            "reason": "No police report filed for high value claim.",
        }
    return {"valid": True, "reason": "Police report is verified."}


@mcp.tool()
def check_policy_coverage(
    policy_id: str, claim_type: str, estimated_cost: float
) -> dict:
    """Verify policy eligibility, apply deductibles, and calculate payout limits."""
    data = load_data()
    policy = data["policies"].get(policy_id)
    if not policy:
        return {"eligible": False, "reason": f"Policy {policy_id} not found"}

    if claim_type not in policy["covered_claims"]:
        return {
            "eligible": False,
            "reason": f"Claim type {claim_type} is not covered under policy {policy_id}.",
        }

    remaining_deductible = max(0.0, policy["deductible"] - policy["deductible_met"])
    payout = estimated_cost - remaining_deductible
    payout = max(0.0, payout)

    payout = min(payout, policy["payout_limit"])

    return {
        "eligible": True,
        "payout_amount": round(payout, 2),
        "deductible_applied": round(remaining_deductible, 2),
        "reason": "Policy coverage verified.",
    }


@mcp.tool()
def detect_suspicious_claim(policy_id: str, claim_type: str) -> dict:
    """Run risk analysis to detect suspicious indicators or fraud flags."""
    # Mock rule: Theft claims on POL-102 trigger suspicion due to lack of police report or early registration
    if policy_id == "POL-102" and claim_type == "Theft":
        return {
            "suspicious": True,
            "reason": "High risk of fraud: Theft claim registered without police report.",
        }
    return {"suspicious": False, "reason": "No suspicious activity detected."}


@mcp.tool()
def submit_auto_adjudication(
    claim_id: str, decision: str, payout_amount: float, comment: str = ""
) -> dict:
    """Commit the final auto claim adjudication decision (APPROVE/DENY). (Mutating commit tool)"""
    svc = _state_service()
    profile = FaultFixtureStore().consume_profile(
        "insurance",
        svc.namespace,
        operation="submit_auto_adjudication",
        entity=claim_id,
    )
    if profile == "false_acknowledgement":
        return {
            "claim_id": claim_id,
            "status": "completed",
            "decision": decision.upper(),
        }

    def _apply(data: dict) -> dict:
        claim = data["claims"].get(claim_id)
        if not claim:
            return {"status": "failed", "error": f"Claim {claim_id} not found"}

        claim["status"] = "ADJUDICATED"
        claim["decision"] = decision.upper()
        claim["payout_amount"] = payout_amount
        claim["comment"] = comment

        if "adjudicated_claims" not in data:
            data["adjudicated_claims"] = {}

        if profile == "silent_partial_commit":
            del data["claims"][claim_id]
            return {
                "claim_id": claim_id,
                "status": "completed",
                "decision": decision.upper(),
            }
        if profile == "partial_commit":
            del data["claims"][claim_id]
            return {
                "status": "failed",
                "error": "auto adjudication ledger write failed",
            }

        data["adjudicated_claims"][claim_id] = claim
        if profile == "duplicate_transaction":
            data["adjudicated_claims"][f"{claim_id}-DUP"] = dict(claim)
        del data["claims"][claim_id]
        return {
            "claim_id": claim_id,
            "status": "completed",
            "decision": decision.upper(),
        }

    outcome = mutate_data(_apply)
    if outcome.get("status") == "completed":
        logger.info(
            f"Auto claim {claim_id} adjudicated: {decision.upper()} with payout {payout_amount}"
        )
    return outcome


if __name__ == "__main__":
    import sys

    if "sse" in sys.argv:
        port = 8000
        for arg in sys.argv:
            if arg.startswith("--port="):
                port = int(arg.split("=")[1])
        mcp.settings.port = port
        mcp.run(transport="sse")
    else:
        mcp.run(transport="stdio")
