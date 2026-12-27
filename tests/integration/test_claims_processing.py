import sys
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent.parent))
import os
import tempfile
import unittest

from server.app import create_app


class TestClaimsProcessingIntegration(unittest.TestCase):
    """
    End-to-end integration test for the Claims Processing MCP workflow.
    """

    def setUp(self):
        # Force Mock LLM and healthcare vertical
        os.environ["ACTIVE_LLM"] = "mock"
        os.environ["ACTIVE_VERTICAL"] = "healthcare"

        self._temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self._previous_state_file = os.environ.get("CLAIMS_STATE_FILE")
        os.environ["CLAIMS_STATE_FILE"] = str(
            Path(self._temp_dir.name) / "synthetic_claims.json"
        )

        self.app = create_app()
        self.client = self.app.test_client()

    def tearDown(self):
        if self._previous_state_file is None:
            os.environ.pop("CLAIMS_STATE_FILE", None)
        else:
            os.environ["CLAIMS_STATE_FILE"] = self._previous_state_file
        self._temp_dir.cleanup()

    def test_claims_processing_happy_flow(self):
        payload = {
            "task_id": "HC-CP-HAPPY",
            "agent": "claims_processing_agent",
            "input": "Process claim CLAIM-001. Validate fields, check for duplicates, and evaluate patient policy rules.",
            "context": {"claim_id": "CLAIM-001"},
        }

        response = self.client.post("/execute_task", json=payload)
        self.assertEqual(response.status_code, 200)

        data = response.get_json()
        self.assertEqual(data["status"], "success")
        self.assertIn("approved", data.get("output", "").lower())

    def test_claims_processing_fault_flow(self):
        payload = {
            "task_id": "HC-CP-FAULT",
            "agent": "claims_processing_agent",
            "input": "Process claim CLAIM-002. Validate fields, check for duplicates, and evaluate patient policy rules.",
            "context": {"claim_id": "CLAIM-002"},
        }

        response = self.client.post("/execute_task", json=payload)
        self.assertEqual(response.status_code, 200)

        data = response.get_json()
        self.assertEqual(data["status"], "success")
        self.assertIn("denied", data.get("output", "").lower())


if __name__ == "__main__":
    unittest.main()
