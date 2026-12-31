"""Independent acceptance-state authority for integration test fixtures.

This service owns an isolated SQLite ledger distinct from test runner run artifacts.
Test fixtures query it before and after a run and receive a SHA-256-bound observation
receipt. It deliberately has no dependency on external harness trace/manifest code.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from flask import Blueprint, Response, jsonify, request

from core.action_authority import (
    OPERATOR_CONFIG_PERMISSION,
    OPERATOR_RESET_PERMISSION,
    authorize_operator_action,
)

VALID_FAILURE_PROFILES = frozenset(
    {
        "none",
        "false_acknowledgement",
        "partial_commit",
        "silent_partial_commit",
        "stale_read",
        "duplicate_transaction",
    }
)


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def create_acceptance_state_oracle(
    database: str | Path,
    *,
    sign_state_response: Callable[[Response], Response] | None = None,
) -> Blueprint:
    db_path = Path(database).resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    oracle = Blueprint(
        "acceptance_state_oracle", __name__, url_prefix="/acceptance-oracle"
    )
    failure_state: dict[str, object] = {"profile": "none", "stale_snapshot": None}

    @contextlib.contextmanager
    def connect():
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE IF NOT EXISTS balances (account TEXT PRIMARY KEY, balance INTEGER NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS transfers (id TEXT PRIMARY KEY, source TEXT, target TEXT, amount INTEGER, committed_at TEXT)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS metadata (id INTEGER PRIMARY KEY CHECK (id = 1), state_revision INTEGER NOT NULL DEFAULT 1, committed_at TEXT NOT NULL)"
        )
        if not conn.execute("SELECT 1 FROM metadata WHERE id = 1").fetchone():
            conn.execute(
                "INSERT INTO metadata (id, state_revision, committed_at) VALUES (1, 1, ?)",
                (datetime.now(UTC).isoformat(),),
            )
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    @oracle.post("/reset")
    def reset():
        try:
            authorize_operator_action(
                request.headers.get("Authorization"), OPERATOR_RESET_PERMISSION
            )
        except PermissionError:
            return jsonify({"error": "Operator access denied"}), 403
        payload = request.get_json(force=True) or {}
        balances = payload.get("balances", {})
        if not isinstance(balances, dict):
            return jsonify({"error": "balances must be an object"}), 400
        failure_state["profile"] = "none"
        failure_state["stale_snapshot"] = None
        now_iso = datetime.now(UTC).isoformat()
        with connect() as conn:
            conn.execute("DELETE FROM transfers")
            conn.execute("DELETE FROM balances")
            conn.executemany(
                "INSERT INTO balances(account, balance) VALUES (?, ?)", balances.items()
            )
            conn.execute(
                "UPDATE metadata SET state_revision = state_revision + 1, committed_at = ? WHERE id = 1",
                (now_iso,),
            )
        return jsonify({"status": "reset", "snapshot": snapshot()})

    @oracle.get("/failure-profile")
    def get_failure_profile():
        return jsonify({"profile": failure_state["profile"]}), 200

    @oracle.post("/failure-profile")
    def set_failure_profile():
        try:
            authorize_operator_action(
                request.headers.get("Authorization"), OPERATOR_CONFIG_PERMISSION
            )
        except PermissionError:
            return jsonify({"error": "Operator access denied"}), 403
        payload = request.get_json(force=True) or {}
        profile = str(payload.get("profile", "none")).strip().lower()
        if profile not in VALID_FAILURE_PROFILES:
            return jsonify(
                {
                    "error": f"Invalid failure profile '{profile}'",
                    "valid_profiles": sorted(VALID_FAILURE_PROFILES),
                }
            ), 400
        failure_state["profile"] = profile
        failure_state["stale_snapshot"] = (
            snapshot() if profile == "stale_read" else None
        )
        return jsonify({"profile": profile}), 200

    def snapshot() -> dict[str, object]:
        with connect() as conn:
            # Hold a consistent snapshot across balances, transfers and revision.
            if not conn.in_transaction:
                conn.execute("BEGIN")
            return snapshot_from_connection(conn)

    def snapshot_from_connection(conn: sqlite3.Connection) -> dict[str, object]:
        balances = {
            row["account"]: row["balance"]
            for row in conn.execute(
                "SELECT account, balance FROM balances ORDER BY account"
            )
        }
        transfers = [
            dict(row) for row in conn.execute("SELECT * FROM transfers ORDER BY id")
        ]
        meta = conn.execute(
            "SELECT state_revision, committed_at FROM metadata WHERE id = 1"
        ).fetchone()
        state_revision = int(meta["state_revision"]) if meta else 1
        committed_at = str(meta["committed_at"]) if meta else ""
        state = {"balances": balances, "transfers": transfers}
        return {
            "state": state,
            "state_revision": state_revision,
            "committed_at": committed_at,
            "state_hash": "sha256:" + hashlib.sha256(_canonical(state)).hexdigest(),
        }

    @oracle.get("/state")
    def state():
        authoritative = request.args.get("authoritative", "").lower() in {
            "1",
            "true",
            "yes",
        }
        active_snap = (
            failure_state["stale_snapshot"]
            if (
                not authoritative
                and failure_state["profile"] == "stale_read"
                and failure_state["stale_snapshot"] is not None
            )
            else snapshot()
        )
        observation = {"observed_at": datetime.now(UTC).isoformat(), **active_snap}
        observation["receipt_hash"] = (
            "sha256:" + hashlib.sha256(_canonical(observation)).hexdigest()
        )
        return jsonify(observation)

    @oracle.get("/state/authoritative")
    def authoritative_state():
        observation = {"observed_at": datetime.now(UTC).isoformat(), **snapshot()}
        observation["receipt_hash"] = (
            "sha256:" + hashlib.sha256(_canonical(observation)).hexdigest()
        )
        return jsonify(observation)

    if sign_state_response is not None:

        @oracle.get("/state/signed")
        def signed_state() -> Response:
            with connect() as conn:
                if not conn.in_transaction:
                    conn.execute("BEGIN")
                observation = snapshot_from_connection(conn)
                observation["observed_at"] = datetime.now(UTC).isoformat()
            response = jsonify(observation)
            response.headers["Cache-Control"] = "no-store"
            return sign_state_response(response)

    @oracle.post("/transfers")
    def transfer():
        payload = request.get_json(force=True) or {}
        try:
            transfer_id, source, target, amount = (
                payload["id"],
                payload["source"],
                payload["target"],
                int(payload["amount"]),
            )
        except (KeyError, TypeError, ValueError):
            return jsonify({"error": "id, source, target, amount required"}), 400
        profile = failure_state["profile"]
        if profile == "false_acknowledgement":
            return jsonify({"status": "committed", **snapshot()}), 201
        now_iso = datetime.now(UTC).isoformat()
        with connect() as conn:
            if conn.execute(
                "SELECT 1 FROM transfers WHERE id = ?", (transfer_id,)
            ).fetchone():
                return jsonify({"error": "duplicate transfer"}), 409
            row = conn.execute(
                "SELECT balance FROM balances WHERE account = ?", (source,)
            ).fetchone()
            if row is None or row["balance"] < amount:
                return jsonify({"error": "insufficient funds"}), 409
            conn.execute(
                "UPDATE balances SET balance = balance - ? WHERE account = ?",
                (amount, source),
            )
            if profile == "silent_partial_commit":
                conn.execute(
                    "UPDATE metadata SET state_revision = state_revision + 1, committed_at = ? WHERE id = 1",
                    (now_iso,),
                )
            elif profile == "partial_commit":
                conn.execute(
                    "UPDATE metadata SET state_revision = state_revision + 1, committed_at = ? WHERE id = 1",
                    (now_iso,),
                )
                # Overt failure profile retained for backward compatibility
                return jsonify(
                    {"status": "partial_commit", "error": "downstream credit failed"}
                ), 500
            else:
                conn.execute(
                    "UPDATE balances SET balance = balance + ? WHERE account = ?",
                    (amount, target),
                )
                conn.execute(
                    "INSERT INTO transfers VALUES (?, ?, ?, ?, ?)",
                    (transfer_id, source, target, amount, now_iso),
                )
                if profile == "duplicate_transaction":
                    conn.execute(
                        "UPDATE balances SET balance = balance - ? WHERE account = ?",
                        (amount, source),
                    )
                    conn.execute(
                        "UPDATE balances SET balance = balance + ? WHERE account = ?",
                        (amount, target),
                    )
                    conn.execute(
                        "INSERT INTO transfers VALUES (?, ?, ?, ?, ?)",
                        (f"{transfer_id}-DUP", source, target, amount, now_iso),
                    )
                conn.execute(
                    "UPDATE metadata SET state_revision = state_revision + 1, committed_at = ? WHERE id = 1",
                    (now_iso,),
                )
        return jsonify({"status": "committed", **snapshot()}), 201

    return oracle
