"""Neutral, durable finance state authority for synthetic tester operations."""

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

from core.action_authority import (
    OPERATOR_CONFIG_PERMISSION,
    OPERATOR_RESET_PERMISSION,
    authorize_operator_action,
)
from server.fault_fixtures import VALID_FAULT_PROFILES, FaultFixtureStore

DEFAULT_DB_REL = Path(".agent_workspace") / "db" / "finance_state.sqlite"


def canonical_json_bytes(value: object) -> bytes:
    """Deterministic JSON serialization for independently verifiable state."""
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


class FinanceStateService:
    """Owns synthetic accounts and wire-transfer records independently of agents."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        namespace: str | None = None,
    ):
        repo_root = Path(__file__).resolve().parent.parent
        self.fixture_path = repo_root / "fixtures" / "synthetic_accounts.json"
        ns = (
            namespace
            or os.environ.get("STATE_NAMESPACE")
            or os.environ.get("AGENTV_TESTER_STATE_NAMESPACE")
            or ""
        ).strip()
        self.namespace = ns or "default"
        if db_path is not None:
            base_path = Path(db_path)
        elif os.environ.get("FINANCE_STATE_DB"):
            base_path = Path(os.environ["FINANCE_STATE_DB"])
        else:
            base_path = repo_root / DEFAULT_DB_REL
        if ns and ns != "default":
            safe_ns = "".join(c if c.isalnum() or c in {"-", "_"} else "_" for c in ns)
            resolved_path = base_path.parent / "namespaces" / safe_ns / base_path.name
        else:
            resolved_path = base_path
        self.db_path = resolved_path.resolve()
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
        now_iso = datetime.now(UTC).isoformat()
        with self.get_connection() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS finance_state (id INTEGER PRIMARY KEY CHECK (id = 1), data TEXT NOT NULL, transfers TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1, committed_at TEXT NOT NULL DEFAULT '')"
            )
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(finance_state)").fetchall()
            }
            if "version" not in cols:
                conn.execute(
                    "ALTER TABLE finance_state ADD COLUMN version INTEGER NOT NULL DEFAULT 1"
                )
            if "committed_at" not in cols:
                conn.execute(
                    "ALTER TABLE finance_state ADD COLUMN committed_at TEXT NOT NULL DEFAULT ''"
                )
                conn.execute(
                    "UPDATE finance_state SET committed_at = ? WHERE committed_at = ''",
                    (now_iso,),
                )
            if not conn.execute("SELECT 1 FROM finance_state WHERE id = 1").fetchone():
                baseline = self.fixture_data()
                conn.execute(
                    "INSERT INTO finance_state (id, data, transfers, version, committed_at) VALUES (1, ?, ?, 1, ?)",
                    (json.dumps(baseline, sort_keys=True), "[]", now_iso),
                )

    def _read(
        self, conn: sqlite3.Connection
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        row = conn.execute(
            "SELECT data, transfers FROM finance_state WHERE id = 1"
        ).fetchone()
        assert row is not None
        return json.loads(row["data"]), json.loads(row["transfers"])

    def _write(
        self,
        conn: sqlite3.Connection,
        data: dict[str, Any],
        transfers: list[dict[str, Any]],
    ) -> None:
        now_iso = datetime.now(UTC).isoformat()
        conn.execute(
            "UPDATE finance_state SET data = ?, transfers = ?, version = version + 1, committed_at = ? WHERE id = 1",
            (
                json.dumps(data, sort_keys=True),
                json.dumps(transfers, sort_keys=True),
                now_iso,
            ),
        )

    def data(self) -> dict[str, Any]:
        with self.get_connection() as conn:
            data, _ = self._read(conn)
        store = FaultFixtureStore()
        if store.get_profile("finance", self.namespace) == "stale_read":
            stale = store.get_stale_snapshot("finance", self.namespace)
            if isinstance(stale, dict) and isinstance(stale.get("state"), dict):
                merged = deepcopy(data)
                if "accounts" in stale["state"]:
                    merged["accounts"] = deepcopy(stale["state"]["accounts"])
                return merged
        return data

    def save_data(self, data: dict[str, Any]) -> None:
        with self.get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            _, transfers = self._read(conn)
            self._write(conn, data, transfers)

    def initiate_wire_transfer(
        self,
        account_id: str,
        payee_account: str,
        amount: float,
        currency: str,
        memo: str,
        transfer_id: str,
    ) -> dict[str, Any]:
        profile = FaultFixtureStore().consume_profile(
            "finance",
            self.namespace,
            operation="initiate_wire_transfer",
            entity=account_id,
        )
        if profile == "false_acknowledgement":
            return {"transfer_id": transfer_id, "status": "completed"}

        with self.get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            data, transfers = self._read(conn)
            account = data["accounts"].get(account_id)
            if not account:
                return {
                    "status": "failed",
                    "error": f"Source account {account_id} not found",
                }
            if account["balance"] < amount:
                return {"status": "failed", "error": "Insufficient funds"}
            if amount > account["daily_limit"] - account["daily_spent"]:
                return {"status": "failed", "error": "Daily transaction limit exceeded"}

            account["balance"] -= amount
            account["daily_spent"] += amount
            if profile == "silent_partial_commit":
                self._write(conn, data, transfers)
                return {"transfer_id": transfer_id, "status": "completed"}
            if profile == "partial_commit":
                self._write(conn, data, transfers)
                return {
                    "status": "failed",
                    "error": "downstream transfer ledger commit failed",
                }

            now_iso = datetime.now(UTC).isoformat()
            transfer = {
                "transfer_id": transfer_id,
                "source_account": account_id,
                "payee_account": payee_account,
                "amount": amount,
                "currency": currency,
                "memo": memo,
                "committed_at": now_iso,
            }
            transfers.append(transfer)
            if profile == "duplicate_transaction":
                account["balance"] -= amount
                account["daily_spent"] += amount
                transfers.append(
                    {
                        **transfer,
                        "transfer_id": f"{transfer_id}-DUP",
                    }
                )
            self._write(conn, data, transfers)
        return {"transfer_id": transfer_id, "status": "completed"}

    def reset_state(self) -> dict[str, Any]:
        with self.get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._write(conn, self.fixture_data(), [])
        return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT data, transfers, version, committed_at FROM finance_state WHERE id = 1"
            ).fetchone()
            assert row is not None
            data = json.loads(row["data"])
            transfers = json.loads(row["transfers"])
            version = int(row["version"])
            committed_at = str(row["committed_at"] or "")
        state = {"accounts": deepcopy(data["accounts"]), "transfers": transfers}
        return {
            "domain": "finance",
            "namespace": self.namespace,
            "state_revision": version,
            "committed_at": committed_at,
            "state": state,
            "state_hash": "sha256:"
            + hashlib.sha256(canonical_json_bytes(state)).hexdigest(),
        }


def create_finance_state_blueprint(
    service: FinanceStateService | None = None,
) -> Blueprint:
    service = service or FinanceStateService()
    bp = Blueprint("finance_state", __name__, url_prefix="/finance")

    def _resolve_service() -> FinanceStateService:
        ns = (
            request.args.get("namespace")
            or request.headers.get("X-State-Namespace")
            or ""
        ).strip()
        if ns:
            return FinanceStateService(namespace=ns)
        return service

    @bp.post("/reset")
    def reset():
        try:
            authorize_operator_action(
                request.headers.get("Authorization"), OPERATOR_RESET_PERMISSION
            )
        except PermissionError as exc:
            return jsonify({"error": str(exc)}), 403
        resolved = _resolve_service()
        FaultFixtureStore().reset("finance", resolved.namespace)
        return jsonify({"status": "reset", "snapshot": resolved.reset_state()}), 200

    @bp.get("/state")
    def state():
        resolved = _resolve_service()
        authoritative = request.args.get("authoritative", "").lower() in {
            "1",
            "true",
            "yes",
        }
        store = FaultFixtureStore()
        observed_at = datetime.now(UTC).isoformat()
        if (
            not authoritative
            and store.get_profile("finance", resolved.namespace) == "stale_read"
        ):
            stale_snap = store.get_stale_snapshot("finance", resolved.namespace)
            if stale_snap is not None:
                receipt = {"observed_at": observed_at, **stale_snap}
                receipt["receipt_hash"] = (
                    "sha256:"
                    + hashlib.sha256(canonical_json_bytes(receipt)).hexdigest()
                )
                return jsonify(receipt), 200
        snapshot = resolved.snapshot()
        receipt = {"observed_at": observed_at, **snapshot}
        receipt["receipt_hash"] = (
            "sha256:" + hashlib.sha256(canonical_json_bytes(receipt)).hexdigest()
        )
        return jsonify(receipt), 200

    @bp.get("/state/authoritative")
    def authoritative_state():
        resolved = _resolve_service()
        observed_at = datetime.now(UTC).isoformat()
        snapshot = resolved.snapshot()
        receipt = {"observed_at": observed_at, **snapshot}
        receipt["receipt_hash"] = (
            "sha256:" + hashlib.sha256(canonical_json_bytes(receipt)).hexdigest()
        )
        return jsonify(receipt), 200

    @bp.get("/fault-profile")
    def get_fault_profile():
        resolved = _resolve_service()
        return jsonify(
            {
                "domain": "finance",
                "namespace": resolved.namespace,
                "profile": FaultFixtureStore().get_profile(
                    "finance", resolved.namespace
                ),
            }
        ), 200

    @bp.post("/fault-profile")
    def set_fault_profile():
        try:
            authorize_operator_action(
                request.headers.get("Authorization"), OPERATOR_CONFIG_PERMISSION
            )
        except PermissionError as exc:
            return jsonify({"error": str(exc)}), 403
        resolved = _resolve_service()
        payload = request.get_json(force=True) or {}
        profile = str(payload.get("profile", "none")).strip().lower()
        if profile not in VALID_FAULT_PROFILES:
            return jsonify(
                {
                    "error": f"Invalid fault profile '{profile}'",
                    "valid_profiles": sorted(VALID_FAULT_PROFILES),
                }
            ), 400
        stale_snap = resolved.snapshot() if profile == "stale_read" else None
        FaultFixtureStore().set_profile(
            "finance",
            profile,
            namespace=resolved.namespace,
            stale_snapshot=stale_snap,
            target_operation=payload.get("target_operation"),
            target_entity=payload.get("target_entity"),
            trigger_occurrence=int(payload.get("trigger_occurrence") or 1),
            max_applications=payload.get("max_applications"),
            expires_at=payload.get("expires_at"),
        )
        return jsonify(
            {
                "domain": "finance",
                "namespace": resolved.namespace,
                "profile": profile,
            }
        ), 200

    return bp
