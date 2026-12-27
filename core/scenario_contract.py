"""Versioned scenario contract loading and fixture digest helpers."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

SCENARIO_SCHEMA_VERSION = "1.0"


class ScenarioContract(BaseModel):
    schema_version: str = Field(default=SCENARIO_SCHEMA_VERSION, min_length=1)
    task_id: str = Field(..., min_length=1)
    agent: str = Field(..., min_length=1)
    input: str = Field(..., min_length=1)
    context: dict[str, Any] = Field(default_factory=dict)


def compute_fixture_digests(fixtures_dir: Path | None = None) -> dict[str, str]:
    """Compute deterministic SHA-256 digests for all committed JSON fixtures."""
    root = fixtures_dir or (Path(__file__).resolve().parent.parent / "fixtures")
    if not root.exists():
        return {}
    digests: dict[str, str] = {}
    for path in sorted(root.glob("*.json")):
        raw = path.read_bytes()
        digests[path.name] = "sha256:" + hashlib.sha256(raw).hexdigest()
    return digests


def load_scenario_contract(path: Path) -> dict[str, Any]:
    """Load, validate, and digest a scenario YAML file."""
    with path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise TypeError(f"Scenario file '{path}' must decode to a mapping.")
    raw_contract = dict(data)
    raw_contract.setdefault("schema_version", SCENARIO_SCHEMA_VERSION)
    validated = ScenarioContract(**raw_contract)
    contract = {**raw_contract, **validated.model_dump()}
    canonical = json.dumps(contract, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    contract["scenario_digest"] = "sha256:" + hashlib.sha256(canonical).hexdigest()
    return contract
