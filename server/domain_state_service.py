"""Generic durable domain state authority for synthetic tester verticals."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
from collections.abc import Callable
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
        namespace: str | None = None,
    ):
        self.domain = domain
        self.env_db_var = env_db_var
        repo_root = Path(__file__).resolve().parent.parent
        self.fixture_path = repo_root / "fixtures" / fixture_filename
        ns = (
            namespace
            or os.environ.get("STATE_NAMESPACE")
            or os.environ.get("AGENTV_TESTER_STATE_NAMESPACE")
            or ""
        ).strip()
        self.namespace = ns or "default"
        if db_path is not None:
            base_path = Path(db_path)
        elif os.environ.get(env_db_var):
            base_path = Path(os.environ[env_db_var])
        else:
            base_path = repo_root / ".agent_workspace" / "db" / f"{domain}_state.sqlite"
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
                "CREATE TABLE IF NOT EXISTS domain_state (id INTEGER PRIMARY KEY CHECK (id = 1), data TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1, committed_at TEXT NOT NULL DEFAULT '')"
            )
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(domain_state)").fetchall()
            }
            if "version" not in cols:
                conn.execute(
                    "ALTER TABLE domain_state ADD COLUMN version INTEGER NOT NULL DEFAULT 1"
                )
            if "committed_at" not in cols:
                conn.execute(
                    "ALTER TABLE domain_state ADD COLUMN committed_at TEXT NOT NULL DEFAULT ''"
                )
                conn.execute(
                    "UPDATE domain_state SET committed_at = ? WHERE committed_at = ''",
                    (now_iso,),
                )
            if not conn.execute("SELECT 1 FROM domain_state WHERE id = 1").fetchone():
                conn.execute(
                    "INSERT INTO domain_state (id, data, version, committed_at) VALUES (1, ?, 1, ?)",
                    (json.dumps(self.fixture_data(), sort_keys=True), now_iso),
                )

    def data(self) -> dict[str, Any]:
        store = FaultFixtureStore()
        if store.get_profile(self.domain, self.namespace) == "stale_read":
            stale = store.get_stale_snapshot(self.domain, self.namespace)
            if isinstance(stale, dict) and isinstance(stale.get("state"), dict):
                return deepcopy(stale["state"])
        with self.get_connection() as conn:
            row = conn.execute("SELECT data FROM domain_state WHERE id = 1").fetchone()
            assert row is not None
            return json.loads(row["data"])

    def save_data(
        self, data: dict[str, Any], expected_version: int | None = None
    ) -> int:
        now_iso = datetime.now(UTC).isoformat()
        with self.get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if expected_version is not None:
                cur = conn.execute(
                    "UPDATE domain_state SET data = ?, version = version + 1, committed_at = ? WHERE id = 1 AND version = ?",
                    (json.dumps(data, sort_keys=True), now_iso, expected_version),
                )
                if cur.rowcount != 1:
                    raise RuntimeError(
                        "Concurrent state modification detected (version mismatch)"
                    )
            else:
                conn.execute(
                    "UPDATE domain_state SET data = ?, version = version + 1, committed_at = ? WHERE id = 1",
                    (json.dumps(data, sort_keys=True), now_iso),
                )
            row = conn.execute(
                "SELECT version FROM domain_state WHERE id = 1"
            ).fetchone()
            assert row is not None
            return int(row["version"])

    def mutate(self, updater: Callable[[dict[str, Any]], Any]) -> Any:
        """Atomically read, transform, and persist domain state inside BEGIN IMMEDIATE."""
        now_iso = datetime.now(UTC).isoformat()
        with self.get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT data FROM domain_state WHERE id = 1").fetchone()
            assert row is not None
            current = json.loads(row["data"])
            result = updater(current)
            conn.execute(
                "UPDATE domain_state SET data = ?, version = version + 1, committed_at = ? WHERE id = 1",
                (json.dumps(current, sort_keys=True), now_iso),
            )
            return result

    def reset_state(self) -> dict[str, Any]:
        now_iso = datetime.now(UTC).isoformat()
        with self.get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE domain_state SET data = ?, version = version + 1, committed_at = ? WHERE id = 1",
                (json.dumps(self.fixture_data(), sort_keys=True), now_iso),
            )
        return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT data, version, committed_at FROM domain_state WHERE id = 1"
            ).fetchone()
            assert row is not None
            state = deepcopy(json.loads(row["data"]))
            version = int(row["version"])
            committed_at = str(row["committed_at"] or "")
        return {
            "domain": self.domain,
            "namespace": self.namespace,
            "version": version,
            "state_revision": version,
            "committed_at": committed_at,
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

    def _resolve_service() -> DomainStateService:
        ns = (
            request.args.get("namespace")
            or request.headers.get("X-State-Namespace")
            or ""
        ).strip()
        if ns:
            return DomainStateService(
                service.domain,
                service.fixture_path.name,
                service.env_db_var,
                namespace=ns,
            )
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
        FaultFixtureStore().reset(resolved.domain, resolved.namespace)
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
            and store.get_profile(resolved.domain, resolved.namespace) == "stale_read"
        ):
            stale_snap = store.get_stale_snapshot(resolved.domain, resolved.namespace)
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
                "domain": resolved.domain,
                "namespace": resolved.namespace,
                "profile": FaultFixtureStore().get_profile(
                    resolved.domain, resolved.namespace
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
            resolved.domain,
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
                "domain": resolved.domain,
                "namespace": resolved.namespace,
                "profile": profile,
            }
        ), 200

    return bp
