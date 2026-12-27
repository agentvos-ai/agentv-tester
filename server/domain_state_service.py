"""Generic durable domain state authority for synthetic tester verticals."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from flask import Blueprint, jsonify, request

from core.action_authority import OPERATOR_RESET_PERMISSION, authorize_operator_action


def canonical_json_bytes(value: object) -> bytes:
    """Deterministic JSON serialization for independently verifiable state."""
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


class DomainStateService:
    """Owns durable SQLite state for a vertical independently of agents."""

    def __init__(
        self,
        domain: str,
        fixture_filename: str,
        env_db_var: str,
        db_path: str | Path | None = None,
    ):
        self.domain = domain
        repo_root = Path(__file__).resolve().parent.parent
        self.fixture_path = repo_root / "fixtures" / fixture_filename
        default_rel = Path(".agent_workspace") / "db" / f"{domain}_state.sqlite"
        self.db_path = Path(
            db_path or os.environ.get(env_db_var) or (repo_root / default_rel)
        ).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_db()

    @contextlib.contextmanager
    def get_connection(self):
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def fixture_data(self) -> dict[str, Any]:
        with self.fixture_path.open(encoding="utf-8") as fixture:
            return json.load(fixture)

    def init_db(self) -> None:
        with self.get_connection() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS domain_state (id INTEGER PRIMARY KEY CHECK (id = 1), data TEXT NOT NULL)"
            )
            if not conn.execute("SELECT 1 FROM domain_state WHERE id = 1").fetchone():
                conn.execute(
                    "INSERT INTO domain_state (id, data) VALUES (1, ?)",
                    (json.dumps(self.fixture_data(), sort_keys=True),),
                )

    def data(self) -> dict[str, Any]:
        with self.get_connection() as conn:
            row = conn.execute("SELECT data FROM domain_state WHERE id = 1").fetchone()
            assert row is not None
            return json.loads(row["data"])

    def save_data(self, data: dict[str, Any]) -> None:
        with self.get_connection() as conn:
            conn.execute(
                "UPDATE domain_state SET data = ? WHERE id = 1",
                (json.dumps(data, sort_keys=True),),
            )

    def reset_state(self) -> dict[str, Any]:
        with self.get_connection() as conn:
            conn.execute(
                "UPDATE domain_state SET data = ? WHERE id = 1",
                (json.dumps(self.fixture_data(), sort_keys=True),),
            )
        return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        state = deepcopy(self.data())
        return {
            "domain": self.domain,
            "state": state,
            "state_hash": "sha256:"
            + hashlib.sha256(canonical_json_bytes(state)).hexdigest(),
        }


def create_domain_state_blueprint(
    service: DomainStateService,
    url_prefix: str,
    name: str,
) -> Blueprint:
    bp = Blueprint(name, __name__, url_prefix=url_prefix)

    @bp.post("/reset")
    def reset():
        try:
            authorize_operator_action(
                request.headers.get("Authorization"), OPERATOR_RESET_PERMISSION
            )
        except PermissionError as exc:
            return jsonify({"error": str(exc)}), 403
        return jsonify({"status": "reset", "snapshot": service.reset_state()}), 200

    @bp.get("/state")
    def state():
        observed_at = datetime.now(UTC).isoformat()
        snapshot = service.snapshot()
        receipt = {"observed_at": observed_at, **snapshot}
        receipt["receipt_hash"] = (
            "sha256:" + hashlib.sha256(canonical_json_bytes(receipt)).hexdigest()
        )
        return jsonify(receipt), 200

    return bp
