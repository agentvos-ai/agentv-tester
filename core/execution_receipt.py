"""Unified execution receipt builder and persistence across framework adapters."""

from __future__ import annotations

import hashlib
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
    canonical = json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    receipt["receipt_hash"] = "sha256:" + hashlib.sha256(canonical).hexdigest()
    return receipt


def persist_execution_receipt(receipt: dict[str, Any]) -> str | None:
    """Persist execution receipt JSON and attach stored_receipt metadata when enabled."""
    receipt_dir = os.environ.get("AGENTV_TESTER_EXECUTION_RECEIPTS_DIR")
    if not receipt_dir:
        return None
    execution_id = str(receipt.get("execution_id") or "exec-unknown")
    destination = Path(receipt_dir).resolve() / "executions" / f"{execution_id}.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(receipt, sort_keys=True, ensure_ascii=False).encode("utf-8")
    destination.write_bytes(raw)
    receipt["stored_receipt"] = {
        "name": destination.name,
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    return str(destination)
