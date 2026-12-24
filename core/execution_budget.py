"""Optional monotonic execution and no-progress limits, independent of any vertical."""

import json
import math
import os
import time
from pathlib import Path


class ExecutionBudget:
    def __init__(
        self, *, seconds, call_seconds, repeated_cycles=3, clock=time.monotonic
    ):
        for name, value in (("seconds", seconds), ("call_seconds", call_seconds)):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError(f"{name} must be finite and positive")
        if type(repeated_cycles) is not int or repeated_cycles < 2:
            raise ValueError("repeated_cycles must be an integer >= 2")
        self.seconds, self.call_seconds, self.repeated_cycles = (
            seconds,
            call_seconds,
            repeated_cycles,
        )
        self.clock, self.started = clock, clock()
        self.last_cycle, self.repetitions = None, 0
        self.phase, self.calls = "starting", 0

    @classmethod
    def configured(cls):
        value = os.environ.get("AGENTV_TESTER_RUN_TIMEOUT_SECONDS")
        if value is None:
            return None
        return cls(
            seconds=float(value),
            call_seconds=float(
                os.environ.get("AGENTV_TESTER_MODEL_CALL_TIMEOUT_SECONDS", "300")
            ),
            repeated_cycles=int(
                os.environ.get("AGENTV_TESTER_MAX_REPEATED_TOOL_CYCLES", "3")
            ),
        )

    def check(self, phase):
        self.phase = phase
        remaining = self.seconds - (self.clock() - self.started)
        if remaining <= 0:
            raise TimeoutError(
                f"Execution wall-clock budget exhausted ({self.seconds}s) before {phase}; in-flight external effects require reconciliation"
            )
        return min(remaining, self.call_seconds)

    def observe_cycle(self, cycle):
        fingerprint = json.dumps(cycle, sort_keys=True, ensure_ascii=False, default=str)
        self.repetitions = self.repetitions + 1 if fingerprint == self.last_cycle else 1
        self.last_cycle = fingerprint
        if self.repetitions >= self.repeated_cycles:
            raise TimeoutError(
                f"No-progress execution budget exhausted: {self.repetitions} identical consecutive tool/result cycles"
            )

    def persist(self, execution_id, status):
        directory = os.environ.get("AGENTV_TESTER_EXECUTION_RECEIPTS_DIR")
        if not directory:
            return
        path = Path(directory) / "execution-progress" / (execution_id + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(
                {
                    "execution_id": execution_id,
                    "status": status,
                    "phase": self.phase,
                    "elapsed_seconds": self.clock() - self.started,
                    "budget_seconds": self.seconds,
                    "model_calls": self.calls,
                    "identical_cycles": self.repetitions,
                }
            ),
            encoding="utf-8",
        )
        temporary.replace(path)
