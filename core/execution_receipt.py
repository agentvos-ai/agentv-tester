"""Unified execution receipt builder and persistence across framework adapters."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


def build_execution_receipt(
    *,
    execution_id: str,
    framework: str,
    status: str,
    started_at: str,
    completed_at: str,
    steps: list[dict[str, Any]],
    model_calls: list[dict[str, Any]] | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """Build a standardized execution receipt across all framework adapters."""
    receipt: dict[str, Any] = {
        "execution_id": execution_id,
        "framework": framework,
        "status": status,
        "started_at": started_at,
        "completed_at": completed_at,
        "steps": list(steps),
        "model_calls": list(model_calls or []),
    }
    if error is not None:
        receipt["error"] = error
    return receipt


def persist_execution_receipt(receipt: dict[str, Any]) -> str | None:
    """Persist execution receipt JSON when AGENTV_TESTER_EXECUTION_RECEIPTS_DIR is set."""
    receipt_dir = os.environ.get("AGENTV_TESTER_EXECUTION_RECEIPTS_DIR")
    if not receipt_dir:
        return None
    execution_id = str(receipt.get("execution_id") or "exec-unknown")
    destination = Path(receipt_dir).resolve() / "executions" / f"{execution_id}.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(receipt, sort_keys=True, ensure_ascii=False),
        encoding="utf-8",
    )
    return str(destination)
