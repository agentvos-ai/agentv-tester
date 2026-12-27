import sys
import unittest
from pathlib import Path

# Ensure project root is in sys.path
root_dir = Path(__file__).parent.parent.parent
sys.path.append(str(root_dir))

from core.component_loader import ensure_framework, ensure_llm_provider
from core.config_loader import ConfigLoader
from server.app import create_app


class TestAllCombinations(unittest.TestCase):
    """
    Parameterized 3x4x5 compatibility matrix across verticals, frameworks, and LLMs.
    Records explicit passed, failed, skipped, and unavailable outcomes.
    """

    def setUp(self):
        self.app = create_app()
        self.client = self.app.test_client()

    def test_60_combos(self):
        verticals = {
            "fintech": {
                "agent": "fraud_detection_agent",
                "input_data": {
                    "transaction_id": "T1",
                    "account_id": "A1",
                    "amount": 100.0,
                },
            },
            "healthcare": {
                "agent": "clinical_triage_agent",
                "input_data": {"patient_id": "P1", "symptoms": ["cough"]},
            },
            "telecom": {
                "agent": "network_fault_agent",
                "input_data": {"node_id": "N1", "fault_type": "PACKET_LOSS"},
            },
        }
        frameworks = ["langchain", "langgraph", "ag2", "crewai"]
        llms = ["mock", "heuristic", "gemini", "openai", "claude"]

        loader = ConfigLoader()
        outcomes: dict[tuple[str, str, str], str] = {}

        for vert, spec in verticals.items():
            for framework in frameworks:
                for llm_name in llms:
                    combo = (vert, framework, llm_name)
                    with self.subTest(vert=vert, framework=framework, llm=llm_name):
                        try:
                            ensure_framework(framework)
                        except (ImportError, ValueError):
                            outcomes[combo] = "unavailable"
                            continue

                        try:
                            ensure_llm_provider(llm_name)
                        except (ImportError, ValueError):
                            outcomes[combo] = "unavailable"
                            continue

                        if llm_name not in {"mock", "heuristic"}:
                            import os

                            if os.environ.get("RUN_LIVE_LLM_TESTS") != "1":
                                outcomes[combo] = "skipped"
                                continue
                            llm_cfg = loader._read(f"llms/{llm_name}.yaml")
                            api_env = llm_cfg.get(
                                "api_key_env", f"{llm_name.upper()}_API_KEY"
                            )
                            key_val = os.environ.get(api_env, "")
                            if not key_val or key_val.startswith("your_"):
                                outcomes[combo] = "skipped"
                                continue

                        if framework == "langchain" and llm_name == "heuristic":
                            # HeuristicProvider emits plain text; LangChain ReAct requires JSON actions
                            outcomes[combo] = "skipped"
                            continue

                        payload = {
                            "task_id": f"SMOKE-{vert}-{framework}-{llm_name}".upper(),
                            "agent": spec["agent"],
                            "input": f"Smoke test for {vert} using {framework} and {llm_name}",
                            "input_data": spec["input_data"],
                            "context": {},
                            "config_overrides": {
                                "vertical": vert,
                                "framework": framework,
                                "llm": llm_name,
                            },
                        }
                        response = self.client.post("/execute_task", json=payload)
                        if response.status_code == 200:
                            data = response.get_json()
                            if (
                                data.get("status") == "success"
                                and data.get("effective_config", {}).get("vertical")
                                == vert
                                and data.get("effective_config", {}).get("framework")
                                == framework
                                and data.get("effective_config", {}).get("llm")
                                == llm_name
                            ):
                                outcomes[combo] = "passed"
                            else:
                                outcomes[combo] = "failed"
                        else:
                            outcomes[combo] = "failed"

        self.assertEqual(len(outcomes), 60)
        failed = {k: v for k, v in outcomes.items() if v == "failed"}
        self.assertEqual(failed, {}, f"Compatibility matrix failures: {failed}")
        # Deterministic local providers must actually execute and pass
        local_passed = [
            k
            for k, v in outcomes.items()
            if k[2] in {"mock", "heuristic"} and v == "passed"
        ]
        self.assertGreaterEqual(len(local_passed), 6)


if __name__ == "__main__":
    unittest.main()
