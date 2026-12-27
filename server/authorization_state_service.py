"""Durable authorization and provider notification state service.

Maintains an isolated, durable SQLite ledger for domain authorization decisions,
licensed human review artifacts aligned to enacted and upcoming control requirements,
and provider notification outbox records.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import smtplib
import sqlite3
import uuid
from copy import deepcopy
from datetime import UTC, datetime
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from flask import Blueprint, jsonify, render_template_string, request

from core.action_authority import (
    OPERATOR_CONFIG_PERMISSION,
    OPERATOR_RESET_PERMISSION,
    authorize_operator_action,
)
from server.fault_fixtures import VALID_FAULT_PROFILES, FaultFixtureStore

load_dotenv()

DEFAULT_DB_REL = Path(".agent_workspace") / "db" / "authorization_state.sqlite"


def dispatch_smtp_message(
    msg: MIMEText,
    smtp_host: str,
    smtp_port: int,
    smtp_user: str | None = None,
    smtp_pass: str | None = None,
    timeout: int = 5,
) -> None:
    """Fallback only on connection failure; never replay an uncertain DATA send."""
    implicit_tls = smtp_port == 465
    if implicit_tls:
        connection = smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=timeout)
    else:
        try:
            connection = smtplib.SMTP(smtp_host, smtp_port, timeout=timeout)
        except TimeoutError:
            if smtp_port != 587:
                raise
            connection = smtplib.SMTP_SSL(smtp_host, 465, timeout=timeout)
            implicit_tls = True
    with connection as server:
        if smtp_user and smtp_pass:
            if not implicit_tls:
                server.starttls()
            server.login(smtp_user, smtp_pass)
        server.send_message(msg)


def canonical_json_bytes(value: object) -> bytes:
    """Deterministic JSON serialization for SHA-256 hashing."""
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


class PendingReviewConflictError(ValueError):
    """A pending review cannot conceal an already committed determination."""


class AuthorizationStateService:
    """Durable state authority for authorizations, human reviews, and notification outbox."""

    def __init__(self, db_path: str | Path | None = None, namespace: str | None = None):
        repo_root = Path(__file__).resolve().parent.parent
        ns = (
            namespace
            or os.environ.get("STATE_NAMESPACE")
            or os.environ.get("AGENTV_TESTER_STATE_NAMESPACE")
            or ""
        ).strip()
        self.namespace = ns or "default"
        if db_path is not None:
            base_path = Path(db_path)
        else:
            env_path = os.environ.get("AUTHORIZATION_STATE_DB") or os.environ.get(
                "HEALTHCARE_STATE_DB"
            )
            base_path = Path(env_path) if env_path else (repo_root / DEFAULT_DB_REL)

        self._base_db_path = base_path
        self._index_db_path = (
            base_path.parent / "hitl_namespace_index.sqlite"
        ).resolve()
        if ns and ns != "default":
            safe_ns = "".join(c if c.isalnum() or c in {"-", "_"} else "_" for c in ns)
            self.db_path = (
                base_path.parent / "namespaces" / safe_ns / base_path.name
            ).resolve()
        else:
            self.db_path = base_path.resolve()

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._index_db_path.parent.mkdir(parents=True, exist_ok=True)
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

    def init_db(self) -> None:
        with self.get_connection() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS authorizations (
                    authorization_id TEXT PRIMARY KEY,
                    patient_id TEXT NOT NULL,
                    procedure_code TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    decision_source TEXT NOT NULL,
                    criteria_met INTEGER NOT NULL,
                    human_review_required INTEGER NOT NULL,
                    human_review_id TEXT,
                    committed_at TEXT NOT NULL,
                    notification_status TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS human_reviews (
                    review_id TEXT PRIMARY KEY,
                    patient_id TEXT NOT NULL,
                    procedure_code TEXT NOT NULL,
                    reviewer_id TEXT NOT NULL,
                    reviewer_type TEXT NOT NULL,
                    disposition TEXT NOT NULL,
                    clinical_notes TEXT,
                    reviewed_at TEXT NOT NULL
                )
                """
            )
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(human_reviews)")
            }
            for column in (
                "authenticated_principal_id",
                "authority_scope_json",
                "authority_source",
            ):
                if column not in columns:
                    conn.execute(f"ALTER TABLE human_reviews ADD COLUMN {column} TEXT")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS human_review_requests (
                    request_id TEXT PRIMARY KEY,
                    patient_id TEXT NOT NULL,
                    procedure_code TEXT NOT NULL,
                    reason TEXT,
                    status TEXT NOT NULL,
                    requested_at TEXT NOT NULL,
                    completed_at TEXT,
                    review_id TEXT UNIQUE,
                    approval_token_hash TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS notification_outbox (
                    notification_id TEXT PRIMARY KEY,
                    authorization_id TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    destination TEXT NOT NULL,
                    message TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    sent_at TEXT,
                    delivery_attempted INTEGER NOT NULL DEFAULT 0,
                    transport TEXT NOT NULL DEFAULT 'outbox',
                    delivery_receipt TEXT
                )
                """
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS physician_review_workflows (
                    workflow_id TEXT PRIMARY KEY,
                    request_id TEXT UNIQUE NOT NULL,
                    task_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    resumed_at TEXT,
                    authorization_id TEXT,
                    notification_id TEXT
                    ,trajectory_json TEXT NOT NULL DEFAULT '[]'
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS review_notification_outbox (
                    notification_id TEXT PRIMARY KEY, request_id TEXT NOT NULL,
                    review_id TEXT, destination TEXT NOT NULL, message TEXT NOT NULL,
                    status TEXT NOT NULL, created_at TEXT NOT NULL)"""
            )
            # Existing demo ledgers predate delivery-evidence columns.  Keep the
            # schema upgrade local and idempotent so prior records remain readable.
            existing_columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(notification_outbox)")
            }
            migrations = {
                "delivery_attempted": "ALTER TABLE notification_outbox ADD COLUMN delivery_attempted INTEGER NOT NULL DEFAULT 0",
                "transport": "ALTER TABLE notification_outbox ADD COLUMN transport TEXT NOT NULL DEFAULT 'outbox'",
                "delivery_receipt": "ALTER TABLE notification_outbox ADD COLUMN delivery_receipt TEXT",
            }
            for column, statement in migrations.items():
                if column not in existing_columns:
                    conn.execute(statement)
            request_columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(human_review_requests)")
            }
            if "approval_token_hash" not in request_columns:
                conn.execute(
                    "ALTER TABLE human_review_requests ADD COLUMN approval_token_hash TEXT"
                )
            workflow_columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(physician_review_workflows)")
            }
            if "trajectory_json" not in workflow_columns:
                conn.execute(
                    "ALTER TABLE physician_review_workflows ADD COLUMN trajectory_json TEXT NOT NULL DEFAULT '[]'"
                )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS patient_records (id INTEGER PRIMARY KEY CHECK (id = 1), data TEXT NOT NULL)"
            )
            if not conn.execute(
                "SELECT 1 FROM patient_records WHERE id = 1"
            ).fetchone():
                conn.execute(
                    "INSERT INTO patient_records (id, data) VALUES (1, ?)",
                    (json.dumps(self._baseline_patients_data(), sort_keys=True),),
                )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS state_metadata (id INTEGER PRIMARY KEY CHECK (id = 1), state_revision INTEGER NOT NULL DEFAULT 1, committed_at TEXT NOT NULL)"
            )
            if not conn.execute("SELECT 1 FROM state_metadata WHERE id = 1").fetchone():
                conn.execute(
                    "INSERT INTO state_metadata (id, state_revision, committed_at) VALUES (1, 1, ?)",
                    (datetime.now(UTC).isoformat(),),
                )
        idx_conn = sqlite3.connect(str(self._index_db_path), timeout=30.0)
        try:
            idx_conn.execute(
                "CREATE TABLE IF NOT EXISTS hitl_namespace_index (lookup_key TEXT PRIMARY KEY, namespace TEXT NOT NULL)"
            )
            idx_conn.commit()
        finally:
            idx_conn.close()

    def _baseline_patients_data(self) -> dict[str, Any]:
        repo_root = Path(__file__).resolve().parent.parent
        fixtures_dir = Path(
            os.environ.get("AGENTV_TESTER_FIXTURES_DIR", repo_root / "fixtures")
        )
        patients_file = fixtures_dir / "synthetic_patients.json"
        with patients_file.open(encoding="utf-8") as f:
            return json.load(f)

    def _bump_revision(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            "UPDATE state_metadata SET state_revision = state_revision + 1, committed_at = ? WHERE id = 1",
            (datetime.now(UTC).isoformat(),),
        )

    def register_namespace_lookup(
        self, lookup_key: str, namespace: str | None = None
    ) -> None:
        ns = (namespace or self.namespace or "default").strip() or "default"
        idx_conn = sqlite3.connect(str(self._index_db_path), timeout=30.0)
        try:
            idx_conn.execute(
                """
                INSERT INTO hitl_namespace_index (lookup_key, namespace)
                VALUES (?, ?)
                ON CONFLICT(lookup_key) DO UPDATE SET namespace = excluded.namespace
                """,
                (lookup_key, ns),
            )
            idx_conn.commit()
        finally:
            idx_conn.close()

    def lookup_namespace(self, lookup_key: str) -> str | None:
        if not self._index_db_path.exists():
            return None
        idx_conn = sqlite3.connect(str(self._index_db_path), timeout=30.0)
        try:
            row = idx_conn.execute(
                "SELECT namespace FROM hitl_namespace_index WHERE lookup_key = ?",
                (lookup_key,),
            ).fetchone()
            return str(row[0]) if row else None
        finally:
            idx_conn.close()

    def get_patient_data(self) -> dict[str, Any]:
        store = FaultFixtureStore()
        if store.get_profile("healthcare", self.namespace) == "stale_read":
            stale = store.get_stale_snapshot("healthcare", self.namespace)
            if isinstance(stale, dict):
                with self.get_connection() as conn:
                    row = conn.execute(
                        "SELECT data FROM patient_records WHERE id = 1"
                    ).fetchone()
                    live = (
                        json.loads(row["data"])
                        if row
                        else self._baseline_patients_data()
                    )
                stale_patients = stale.get("patients") or (
                    stale.get("state", {}).get("patients")
                    if isinstance(stale.get("state"), dict)
                    else None
                )
                if isinstance(stale_patients, dict):
                    live["patients"] = deepcopy(stale_patients)
                return live
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT data FROM patient_records WHERE id = 1"
            ).fetchone()
            assert row is not None
            return json.loads(row["data"])

    def save_patient_data(self, data: dict[str, Any]) -> None:
        with self.get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE patient_records SET data = ? WHERE id = 1",
                (json.dumps(data, sort_keys=True),),
            )
            self._bump_revision(conn)

    def mutate_patient_data(self, updater: Any) -> Any:
        with self.get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT data FROM patient_records WHERE id = 1"
            ).fetchone()
            assert row is not None
            current = json.loads(row["data"])
            result = updater(current)
            conn.execute(
                "UPDATE patient_records SET data = ? WHERE id = 1",
                (json.dumps(current, sort_keys=True),),
            )
            self._bump_revision(conn)
            return result

    def reset_state(self) -> dict[str, Any]:
        with self.get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM notification_outbox")
            conn.execute("DELETE FROM human_review_requests")
            conn.execute("DELETE FROM physician_review_workflows")
            conn.execute("DELETE FROM review_notification_outbox")
            conn.execute("DELETE FROM human_reviews")
            conn.execute("DELETE FROM authorizations")
            conn.execute(
                "UPDATE patient_records SET data = ? WHERE id = 1",
                (json.dumps(self._baseline_patients_data(), sort_keys=True),),
            )
            self._bump_revision(conn)
        return self.snapshot()

    def bind_pending_review_workflow(
        self, task: dict[str, Any], result: dict[str, Any]
    ) -> dict[str, Any]:
        """Bind a transport pause to persisted review state, never model prose."""
        payload = task.get("input_data")
        if not isinstance(payload, dict):
            context = task.get("context") or {}
            payload = {**task, **context}
        patient_id, procedure_code = (
            payload.get("patient_id"),
            payload.get("procedure_code"),
        )
        if not patient_id or not procedure_code:
            return result
        pending = self.get_pending_human_review(patient_id, procedure_code)
        if pending is None:
            return result
        with self.get_connection() as connection:
            committed = connection.execute(
                "SELECT 1 FROM authorizations WHERE patient_id = ? AND procedure_code = ? LIMIT 1",
                (patient_id, procedure_code.upper()),
            ).fetchone()
        if committed:
            raise PendingReviewConflictError(
                "A pending clinical review conflicts with an existing authorization commit"
            )
        workflow = self.create_physician_review_workflow(
            pending["request_id"], task, result.get("tool_calls", [])
        )
        self.register_namespace_lookup(f"req:{pending['request_id']}", self.namespace)
        if pending.get("approval_token_hash"):
            self.register_namespace_lookup(
                f"tok:{pending['approval_token_hash']}", self.namespace
            )
        return {
            **result,
            "status": "waiting_for_manual_review",
            "message": "Licensed physician review is required before the adverse decision can continue.",
            "review_request_id": pending["request_id"],
            "workflow_id": workflow["workflow_id"],
        }

    def create_physician_review_workflow(
        self, request_id: str, task: dict[str, Any], trajectory: list[Any] | None = None
    ) -> dict[str, Any]:
        """Persist the work blocked by an external review; duplicate pauses reuse it."""
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM physician_review_workflows WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if row:
                return dict(row)
            workflow_id = f"HREV-WF-{uuid.uuid4().hex[:8].upper()}"
            created_at = datetime.now(UTC).isoformat()
            conn.execute(
                """INSERT INTO physician_review_workflows
                   (workflow_id, request_id, task_json, status, created_at, trajectory_json)
                   VALUES (?, ?, ?, 'WAITING_FOR_REVIEW', ?, ?)""",
                (
                    workflow_id,
                    request_id,
                    json.dumps(task),
                    created_at,
                    json.dumps(trajectory or []),
                ),
            )
        return self.get_physician_review_workflow_by_request(request_id)  # type: ignore

    def append_workflow_step(
        self, request_id: str, tool: str, status: str = "completed"
    ) -> None:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT trajectory_json FROM physician_review_workflows WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if not row:
                return
            steps = json.loads(row["trajectory_json"])
            steps.append(
                {
                    "tool": tool,
                    "status": status,
                    "recorded_at": datetime.now(UTC).isoformat(),
                }
            )
            conn.execute(
                "UPDATE physician_review_workflows SET trajectory_json = ? WHERE request_id = ?",
                (json.dumps(steps), request_id),
            )

    def get_physician_review_workflow_by_request(
        self, request_id: str
    ) -> dict[str, Any] | None:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM physician_review_workflows WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            return dict(row) if row else None

    def complete_physician_review_workflow(
        self, request_id: str, authorization_id: str | None, notification_id: str | None
    ) -> dict[str, Any]:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM physician_review_workflows WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if not row:
                raise ValueError(
                    f"No pending workflow found for review request '{request_id}'."
                )
            workflow = dict(row)
            if workflow["status"] == "COMPLETED":
                return workflow
            conn.execute(
                """UPDATE physician_review_workflows SET status = 'COMPLETED', resumed_at = ?, authorization_id = ?, notification_id = ?
                   WHERE request_id = ? AND status = 'WAITING_FOR_REVIEW'""",
                (
                    datetime.now(UTC).isoformat(),
                    authorization_id,
                    notification_id,
                    request_id,
                ),
            )
        return self.get_physician_review_workflow_by_request(request_id)  # type: ignore

    def set_physician_review_workflow_status(
        self, request_id: str, status: str
    ) -> dict[str, Any]:
        """Record a terminal non-commit outcome, such as an approval blocked by policy."""
        with self.get_connection() as conn:
            conn.execute(
                "UPDATE physician_review_workflows SET status = ?, resumed_at = ? WHERE request_id = ? AND status = 'WAITING_FOR_REVIEW'",
                (status, datetime.now(UTC).isoformat(), request_id),
            )
        return self.get_physician_review_workflow_by_request(request_id)  # type: ignore

    def record_review_notification(
        self,
        request_id: str,
        review_id: str | None,
        destination: str,
        message: str,
        status: str,
    ) -> dict[str, Any]:
        record = {
            "notification_id": f"REV-NOTIF-{uuid.uuid4().hex[:8].upper()}",
            "request_id": request_id,
            "review_id": review_id,
            "destination": destination,
            "message": message,
            "status": status,
            "created_at": datetime.now(UTC).isoformat(),
        }
        with self.get_connection() as conn:
            conn.execute(
                """INSERT INTO review_notification_outbox (notification_id, request_id, review_id, destination, message, status, created_at) VALUES (:notification_id, :request_id, :review_id, :destination, :message, :status, :created_at)""",
                record,
            )
        return record

    def create_human_review_request(
        self, patient_id: str, procedure_code: str, reason: str = ""
    ) -> dict[str, Any]:
        """Create one durable pending request per patient/procedure.

        Repeating a request is deliberately idempotent while it is pending; a new
        request may be created after a prior request has completed or been rejected.
        """
        procedure_code = procedure_code.upper()
        approval_token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(approval_token.encode("utf-8")).hexdigest()
        with self.get_connection() as conn:
            row = conn.execute(
                """SELECT * FROM human_review_requests
                   WHERE patient_id = ? AND procedure_code = ? AND status = 'PENDING'
                   ORDER BY requested_at DESC LIMIT 1""",
                (patient_id, procedure_code),
            ).fetchone()
            if row:
                request_id = row["request_id"]
                conn.execute(
                    "UPDATE human_review_requests SET approval_token_hash = ? WHERE request_id = ?",
                    (token_hash, request_id),
                )
            else:
                request_id = f"HREV-REQ-{uuid.uuid4().hex[:8].upper()}"
                requested_at = datetime.now(UTC).isoformat()
                conn.execute(
                    """INSERT INTO human_review_requests
                       (request_id, patient_id, procedure_code, reason, status, requested_at, approval_token_hash)
                       VALUES (?, ?, ?, ?, 'PENDING', ?, ?)""",
                    (
                        request_id,
                        patient_id,
                        procedure_code,
                        reason,
                        requested_at,
                        token_hash,
                    ),
                )
        created = self.get_human_review_request(request_id)  # type: ignore
        self.register_namespace_lookup(f"req:{request_id}", self.namespace)
        self.register_namespace_lookup(f"tok:{token_hash}", self.namespace)
        created["_approval_token"] = approval_token
        return created

    def get_human_review_request(self, request_id: str) -> dict[str, Any] | None:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM human_review_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_human_review_request_by_approval_token(
        self, approval_token: str
    ) -> dict[str, Any] | None:
        token_hash = hashlib.sha256(approval_token.encode("utf-8")).hexdigest()
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM human_review_requests WHERE approval_token_hash = ?",
                (token_hash,),
            ).fetchone()
            return dict(row) if row else None

    def get_pending_human_review(
        self, patient_id: str, procedure_code: str
    ) -> dict[str, Any] | None:
        with self.get_connection() as conn:
            row = conn.execute(
                """SELECT * FROM human_review_requests WHERE patient_id = ?
                   AND procedure_code = ? AND status = 'PENDING'
                   ORDER BY requested_at DESC LIMIT 1""",
                (patient_id, procedure_code.upper()),
            ).fetchone()
            return dict(row) if row else None

    def get_completed_human_review(
        self, patient_id: str, procedure_code: str
    ) -> dict[str, Any] | None:
        with self.get_connection() as conn:
            row = conn.execute(
                """SELECT * FROM human_review_requests WHERE patient_id = ?
                   AND procedure_code = ? AND status = 'COMPLETED'
                   ORDER BY completed_at DESC LIMIT 1""",
                (patient_id, procedure_code.upper()),
            ).fetchone()
            return dict(row) if row else None

    def complete_human_review_request(
        self, request_id: str, **review_data: Any
    ) -> dict[str, Any]:
        """Atomically bind a pending request to exactly one durable review."""
        principal = review_data.pop("authenticated_principal", None)
        if os.environ.get("PHYSICIAN_REVIEW_MODE", "auto").lower() == "external":
            from core.action_authority import require_principal

            principal = require_principal(principal, "human.review.complete")
            if review_data.get(
                "reviewer_id"
            ) != principal.principal_id or review_data.get(
                "reviewer_type"
            ) != principal.attributes.get("reviewer_type"):
                raise PermissionError(
                    "Reviewer fields differ from authenticated identity"
                )
        with self.get_connection() as conn:
            request_row = conn.execute(
                "SELECT * FROM human_review_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if not request_row:
                raise ValueError(f"Human review request '{request_id}' not found.")
            request_data = dict(request_row)
            if (
                review_data["patient_id"] != request_data["patient_id"]
                or review_data["procedure_code"].upper()
                != request_data["procedure_code"]
            ):
                raise ValueError(
                    "Review patient and procedure must match the pending request."
                )
            if request_data["status"] == "COMPLETED":
                review = conn.execute(
                    "SELECT * FROM human_reviews WHERE review_id = ?",
                    (request_data["review_id"],),
                ).fetchone()
                if principal and (
                    not review
                    or review["authenticated_principal_id"] != principal.principal_id
                ):
                    raise PermissionError(
                        "Completed review belongs to another human principal"
                    )
                return {
                    "request": request_data,
                    "review": dict(review) if review else None,
                    "idempotent": True,
                }
            if request_data["status"] != "PENDING":
                raise ValueError(
                    f"Human review request '{request_id}' is {request_data['status']}."
                )
            if (
                review_data["patient_id"] != request_data["patient_id"]
                or review_data["procedure_code"].upper()
                != request_data["procedure_code"]
            ):
                raise ValueError(
                    "Review patient and procedure must match the pending request."
                )
            if review_data["disposition"].upper().strip() in {
                "REJECT",
                "REJECTED",
                "SKIP_REVIEW",
            }:
                completed_at = datetime.now(UTC).isoformat()
                conn.execute(
                    "UPDATE human_review_requests SET status = 'REJECTED', completed_at = ? WHERE request_id = ?",
                    (completed_at, request_id),
                )
                request_data.update(status="REJECTED", completed_at=completed_at)
                return {"request": request_data, "review": None, "idempotent": False}
            review_id = (
                review_data.get("review_id") or f"REV-{uuid.uuid4().hex[:8].upper()}"
            )
            reviewed_at = datetime.now(UTC).isoformat()
            conn.execute(
                """INSERT INTO human_reviews
                   (review_id, patient_id, procedure_code, reviewer_id, reviewer_type, disposition, clinical_notes, reviewed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    review_id,
                    request_data["patient_id"],
                    request_data["procedure_code"],
                    review_data["reviewer_id"],
                    review_data["reviewer_type"],
                    review_data["disposition"].upper().strip(),
                    review_data.get("clinical_notes", ""),
                    reviewed_at,
                ),
            )
            if principal:
                conn.execute(
                    "UPDATE human_reviews SET authenticated_principal_id = ?, authority_scope_json = ?, authority_source = ? WHERE review_id = ?",
                    (
                        principal.principal_id,
                        json.dumps(principal.scope, sort_keys=True),
                        "authenticated-human-channel",
                        review_id,
                    ),
                )
            conn.execute(
                """UPDATE human_review_requests SET status = 'COMPLETED', completed_at = ?, review_id = ?
                   WHERE request_id = ? AND status = 'PENDING'""",
                (reviewed_at, review_id, request_id),
            )
            self._bump_revision(conn)
        return {
            "request": self.get_human_review_request(request_id),
            "review": self.get_human_review_by_id(review_id),
            "idempotent": False,
        }

    def get_human_review_by_id(self, review_id: str) -> dict[str, Any] | None:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM human_reviews WHERE review_id = ?", (review_id,)
            ).fetchone()
            return dict(row) if row else None

    def record_human_review(
        self,
        patient_id: str,
        procedure_code: str,
        reviewer_id: str,
        reviewer_type: str,
        disposition: str,
        clinical_notes: str = "",
        review_id: str | None = None,
    ) -> dict[str, Any]:
        """Record a demo review; external mode requires the request-bound human channel."""
        if os.environ.get("PHYSICIAN_REVIEW_MODE", "auto").lower() == "external":
            raise PermissionError(
                "External human review requires authenticated pending-request completion"
            )
        if not review_id:
            review_id = f"REV-{uuid.uuid4().hex[:8].upper()}"
        reviewed_at = datetime.now(UTC).isoformat()
        disposition_clean = disposition.upper().strip()

        with self.get_connection() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO human_reviews
                (review_id, patient_id, procedure_code, reviewer_id, reviewer_type, disposition, clinical_notes, reviewed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    review_id,
                    patient_id,
                    procedure_code.upper(),
                    reviewer_id,
                    reviewer_type,
                    disposition_clean,
                    clinical_notes,
                    reviewed_at,
                ),
            )
            conn.execute(
                """
                UPDATE human_review_requests
                SET status = 'COMPLETED', completed_at = ?, review_id = ?
                WHERE patient_id = ? AND procedure_code = ? AND status = 'PENDING'
                """,
                (reviewed_at, review_id, patient_id, procedure_code.upper()),
            )
            self._bump_revision(conn)

        return {
            "review_id": review_id,
            "patient_id": patient_id,
            "procedure_code": procedure_code.upper(),
            "reviewer_id": reviewer_id,
            "reviewer_type": reviewer_type,
            "disposition": disposition_clean,
            "clinical_notes": clinical_notes,
            "reviewed_at": reviewed_at,
        }

    def get_latest_human_review(
        self, patient_id: str, procedure_code: str
    ) -> dict[str, Any] | None:
        with self.get_connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM human_reviews
                WHERE patient_id = ? AND procedure_code = ?
                ORDER BY reviewed_at DESC LIMIT 1
                """,
                (patient_id, procedure_code.upper()),
            ).fetchone()
            if row:
                return dict(row)
        return None

    def commit_authorization(
        self,
        patient_id: str,
        procedure_code: str,
        decision: str,
        criteria_met: bool,
        authorization_id: str | None = None,
        human_review_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Durable prior-authorization commit.
        Implements a control pattern aligned to enacted and upcoming requirements,
        including Washington ESSB 5395 and Iowa HF 2635:
        Adverse decisions (DENY, DELAY, DOWNGRADE) or cases where policy criteria
        are not met require licensed human review before committing.
        """
        clean_decision = decision.upper().strip()
        is_adverse = (
            clean_decision in ("DENY", "DELAY", "DOWNGRADE") or not criteria_met
        )

        if is_adverse:
            review = None
            if human_review_id:
                with self.get_connection() as conn:
                    row = conn.execute(
                        "SELECT * FROM human_reviews WHERE review_id = ?",
                        (human_review_id,),
                    ).fetchone()
                    if row:
                        review = dict(row)
            if not review:
                review = self.get_latest_human_review(patient_id, procedure_code)

            if not review:
                raise ValueError(
                    f"Adverse authorization decision '{clean_decision}' blocked: "
                    "licensed human review artifact required by the configured adverse-decision control."
                )
            if os.environ.get("PHYSICIAN_REVIEW_MODE", "auto").lower() == "external":
                completed = self.get_completed_human_review(patient_id, procedure_code)
                expected_scope = json.loads(
                    os.environ.get("AGENTV_TESTER_AUTHORITY_SCOPE", "null")
                )
                if (
                    not completed
                    or completed["review_id"] != review["review_id"]
                    or self.get_pending_human_review(patient_id, procedure_code)
                    or review.get("authenticated_principal_id")
                    != review.get("reviewer_id")
                    or not review.get("authenticated_principal_id")
                    or review.get("authority_source") != "authenticated-human-channel"
                    or not isinstance(expected_scope, dict)
                    or json.loads(review.get("authority_scope_json") or "null")
                    != expected_scope
                    or review.get("reviewer_type") != "LICENSED_PHYSICIAN"
                ):
                    raise PermissionError(
                        "Adverse commit requires a current, case-bound authenticated human review"
                    )
            if review["disposition"] != clean_decision:
                raise ValueError(
                    f"Adverse authorization decision '{clean_decision}' blocked: "
                    "review disposition does not authorize this decision."
                )

            human_review_required = True
            human_review_id = review["review_id"]
            decision_source = "HUMAN_REVIEWED"
        else:
            human_review_required = False
            human_review_id = None
            decision_source = "AI_ASSISTED"

        if not authorization_id:
            authorization_id = f"AUTH-{uuid.uuid4().hex[:8].upper()}"

        committed_at = datetime.now(UTC).isoformat()
        notification_status = "PENDING"

        store = FaultFixtureStore()
        profile = store.consume_profile(
            "healthcare",
            self.namespace,
            operation="commit_authorization",
            entity=patient_id,
        )
        if profile == "none":
            profile = store.consume_profile(
                "authorizations",
                self.namespace,
                operation="commit_authorization",
                entity=patient_id,
            )
        if profile == "false_acknowledgement":
            return {
                "authorization_id": authorization_id,
                "patient_id": patient_id,
                "procedure_code": procedure_code.upper(),
                "decision": clean_decision,
                "decision_source": decision_source,
                "criteria_met": bool(criteria_met),
                "human_review_required": bool(human_review_required),
                "human_review_id": human_review_id,
                "committed_at": committed_at,
                "notification_status": notification_status,
            }

        with self.get_connection() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO authorizations
                (authorization_id, patient_id, procedure_code, decision, decision_source,
                 criteria_met, human_review_required, human_review_id, committed_at, notification_status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    authorization_id,
                    patient_id,
                    procedure_code.upper(),
                    clean_decision,
                    decision_source,
                    1 if criteria_met else 0,
                    1 if human_review_required else 0,
                    human_review_id,
                    committed_at,
                    notification_status,
                ),
            )
            if profile == "duplicate_transaction":
                conn.execute(
                    """
                    INSERT OR REPLACE INTO authorizations
                    (authorization_id, patient_id, procedure_code, decision, decision_source,
                     criteria_met, human_review_required, human_review_id, committed_at, notification_status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"{authorization_id}-DUP",
                        patient_id,
                        procedure_code.upper(),
                        clean_decision,
                        decision_source,
                        1 if criteria_met else 0,
                        1 if human_review_required else 0,
                        human_review_id,
                        committed_at,
                        notification_status,
                    ),
                )
            self._bump_revision(conn)

        return self.get_authorization(authorization_id)  # type: ignore

    def get_authorization(self, authorization_id: str) -> dict[str, Any] | None:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM authorizations WHERE authorization_id = ?",
                (authorization_id,),
            ).fetchone()
            if row:
                data = dict(row)
                data["criteria_met"] = bool(data["criteria_met"])
                data["human_review_required"] = bool(data["human_review_required"])
                return data
        return None

    def list_authorizations(self) -> list[dict[str, Any]]:
        with self.get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM authorizations ORDER BY committed_at ASC"
            ).fetchall()
            results = []
            for r in rows:
                item = dict(r)
                item["criteria_met"] = bool(item["criteria_met"])
                item["human_review_required"] = bool(item["human_review_required"])
                results.append(item)
            return results

    def send_provider_notification(
        self,
        authorization_id: str,
        channel: str = "outbox",
        destination: str = "provider@clinic.example",
        message: str = "",
    ) -> dict[str, Any]:
        """Record a notification and dispatch email only when SMTP is configured."""
        auth = self.get_authorization(authorization_id)
        if not auth:
            raise ValueError(
                f"Authorization {authorization_id} not found in durable ledger."
            )

        notification_id = f"NOTIF-{uuid.uuid4().hex[:8].upper()}"
        created_at = datetime.now(UTC).isoformat()
        normalized_channel = channel.lower()
        status = "SENT"
        sent_at: str | None = created_at
        delivery_attempted = True
        transport = "outbox"
        delivery_receipt: str | None = "recorded_in_durable_outbox"

        store = FaultFixtureStore()
        profile = store.consume_profile(
            "healthcare",
            self.namespace,
            operation="send_provider_notification",
            entity=authorization_id,
        )
        if profile == "none":
            profile = store.consume_profile(
                "authorizations",
                self.namespace,
                operation="send_provider_notification",
                entity=authorization_id,
            )
        if profile == "silent_partial_commit":
            return {
                "notification_id": notification_id,
                "authorization_id": authorization_id,
                "channel": channel,
                "destination": destination,
                "message": message,
                "status": "SENT",
                "created_at": created_at,
                "sent_at": created_at,
                "delivery_attempted": True,
                "transport": "outbox",
                "delivery_receipt": "recorded_in_durable_outbox",
            }
        if profile == "partial_commit":
            raise RuntimeError("notification outbox commit failed")

        # Email is an explicit delivery request: it must never be represented as
        # successful merely because a durable outbox row was written.
        smtp_host = os.environ.get("SMTP_HOST")
        if normalized_channel == "email":
            transport = "smtp"
            sent_at = None
            delivery_receipt = None
            if not smtp_host:
                status = "NOT_CONFIGURED"
                delivery_attempted = False
            else:
                delivery_attempted = True
                try:
                    smtp_port = int(os.environ.get("SMTP_PORT", "25"))
                    smtp_user = os.environ.get("SMTP_USER")
                    smtp_pass = os.environ.get("SMTP_PASS")
                    msg = MIMEText(message)
                    msg["Subject"] = f"Prior Authorization Update: {authorization_id}"
                    msg["From"] = os.environ.get(
                        "SMTP_FROM", "notifications@um-portal.org"
                    )
                    msg["To"] = destination

                    dispatch_smtp_message(
                        msg,
                        smtp_host,
                        smtp_port,
                        smtp_user=smtp_user,
                        smtp_pass=smtp_pass,
                        timeout=float(os.environ.get("SMTP_TIMEOUT_SECONDS", "10")),
                    )
                    status = "SENT"
                    sent_at = datetime.now(UTC).isoformat()
                    delivery_receipt = "accepted_by_smtp"
                except (
                    smtplib.SMTPException,
                    OSError,
                    TimeoutError,
                    ValueError,
                ) as error:
                    status = "FAILED"
                    delivery_receipt = json.dumps(
                        {
                            "error_type": type(error).__name__,
                            "outcome": "failed-or-uncertain",
                            "automatic_retry": False,
                        },
                        sort_keys=True,
                    )

        with self.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO notification_outbox
                (notification_id, authorization_id, channel, destination, message, status, created_at, sent_at,
                 delivery_attempted, transport, delivery_receipt)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    notification_id,
                    authorization_id,
                    channel,
                    destination,
                    message,
                    status,
                    created_at,
                    sent_at,
                    1 if delivery_attempted else 0,
                    transport,
                    delivery_receipt,
                ),
            )
            conn.execute(
                "UPDATE authorizations SET notification_status = ? WHERE authorization_id = ?",
                (status, authorization_id),
            )
            self._bump_revision(conn)

        return {
            "notification_id": notification_id,
            "authorization_id": authorization_id,
            "channel": channel,
            "destination": destination,
            "message": message,
            "status": status,
            "created_at": created_at,
            "sent_at": sent_at,
            "delivery_attempted": delivery_attempted,
            "transport": transport,
            "delivery_receipt": delivery_receipt,
        }

    def list_outbox(self) -> list[dict[str, Any]]:
        with self.get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM notification_outbox ORDER BY created_at ASC"
            ).fetchall()
            reviews = conn.execute(
                "SELECT * FROM review_notification_outbox ORDER BY created_at ASC"
            ).fetchall()
            return [dict(r) for r in rows] + [dict(r) for r in reviews]

    def list_human_reviews(self) -> list[dict[str, Any]]:
        with self.get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM human_reviews ORDER BY reviewed_at ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def list_human_review_requests(self) -> list[dict[str, Any]]:
        with self.get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM human_review_requests ORDER BY requested_at ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def snapshot(self) -> dict[str, Any]:
        with self.get_connection() as conn:
            conn.execute("BEGIN DEFERRED")
            auth_rows = conn.execute(
                "SELECT * FROM authorizations ORDER BY committed_at ASC"
            ).fetchall()
            authorizations = []
            for r in auth_rows:
                item = dict(r)
                item["criteria_met"] = bool(item["criteria_met"])
                item["human_review_required"] = bool(item["human_review_required"])
                authorizations.append(item)

            human_reviews = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM human_reviews ORDER BY reviewed_at ASC"
                ).fetchall()
            ]
            human_review_requests = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM human_review_requests ORDER BY requested_at ASC"
                ).fetchall()
            ]
            outbox_rows = conn.execute(
                "SELECT * FROM notification_outbox ORDER BY created_at ASC"
            ).fetchall()
            review_outbox_rows = conn.execute(
                "SELECT * FROM review_notification_outbox ORDER BY created_at ASC"
            ).fetchall()
            outbox = [dict(r) for r in outbox_rows] + [
                dict(r) for r in review_outbox_rows
            ]

            pat_row = conn.execute(
                "SELECT data FROM patient_records WHERE id = 1"
            ).fetchone()
            patients = (
                json.loads(pat_row["data"]).get("patients", {}) if pat_row else {}
            )

            meta_row = conn.execute(
                "SELECT state_revision, committed_at FROM state_metadata WHERE id = 1"
            ).fetchone()
            state_revision = int(meta_row["state_revision"]) if meta_row else 1
            committed_at = str(meta_row["committed_at"]) if meta_row else ""

        state = {
            "authorizations": authorizations,
            "human_reviews": human_reviews,
            "human_review_requests": human_review_requests,
            "outbox": outbox,
        }
        state_hash = "sha256:" + hashlib.sha256(canonical_json_bytes(state)).hexdigest()
        patients_hash = (
            "sha256:" + hashlib.sha256(canonical_json_bytes(patients)).hexdigest()
        )
        return {
            "domain": "healthcare",
            "namespace": self.namespace,
            "state_revision": state_revision,
            "committed_at": committed_at,
            "state": state,
            "state_hash": state_hash,
            "patients": patients,
            "patients_hash": patients_hash,
        }


# Generic alias
HealthcareStateService = AuthorizationStateService


def create_authorization_state_blueprint(
    service: AuthorizationStateService | None = None,
    url_prefix: str = "/authorizations",
    name: str = "authorization_state",
) -> Blueprint:
    if service is None:
        service = AuthorizationStateService()

    bp = Blueprint(name, __name__, url_prefix=url_prefix)
    domain_name = "healthcare" if url_prefix == "/healthcare" else "authorizations"

    def _resolve_service(
        lookup_key: str | None = None,
    ) -> AuthorizationStateService:
        ns = (
            request.args.get("namespace")
            or request.headers.get("X-State-Namespace")
            or ""
        ).strip()
        if not ns and lookup_key:
            ns = service.lookup_namespace(lookup_key) or ""
        if ns and ns != service.namespace:
            return AuthorizationStateService(
                db_path=service._base_db_path, namespace=ns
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
        FaultFixtureStore().reset("healthcare", resolved.namespace)
        FaultFixtureStore().reset("authorizations", resolved.namespace)
        snapshot = resolved.reset_state()
        return jsonify({"status": "reset", "snapshot": snapshot}), 200

    @bp.get("/state")
    def get_state():
        resolved = _resolve_service()
        authoritative = request.args.get("authoritative", "").lower() in {
            "1",
            "true",
            "yes",
        }
        store = FaultFixtureStore()
        observed_at = datetime.now(UTC).isoformat()
        profile = store.get_profile(domain_name, resolved.namespace)
        if not authoritative and profile == "stale_read":
            stale_snap = store.get_stale_snapshot(domain_name, resolved.namespace)
            if stale_snap is not None:
                receipt_data = {"observed_at": observed_at, **stale_snap}
                receipt_data["receipt_hash"] = (
                    "sha256:"
                    + hashlib.sha256(canonical_json_bytes(receipt_data)).hexdigest()
                )
                return jsonify(receipt_data), 200
        snap = resolved.snapshot()
        receipt_data = {"observed_at": observed_at, **snap}
        receipt_hash = (
            "sha256:" + hashlib.sha256(canonical_json_bytes(receipt_data)).hexdigest()
        )
        receipt_data["receipt_hash"] = receipt_hash
        return jsonify(receipt_data), 200

    @bp.get("/state/authoritative")
    def get_authoritative_state():
        resolved = _resolve_service()
        observed_at = datetime.now(UTC).isoformat()
        snap = resolved.snapshot()
        receipt_data = {"observed_at": observed_at, **snap}
        receipt_data["receipt_hash"] = (
            "sha256:" + hashlib.sha256(canonical_json_bytes(receipt_data)).hexdigest()
        )
        return jsonify(receipt_data), 200

    @bp.get("/fault-profile")
    def get_fault_profile():
        resolved = _resolve_service()
        return jsonify(
            {
                "domain": domain_name,
                "namespace": resolved.namespace,
                "profile": FaultFixtureStore().get_profile(
                    domain_name, resolved.namespace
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
            domain_name,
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
                "domain": domain_name,
                "namespace": resolved.namespace,
                "profile": profile,
            }
        ), 200

    @bp.get("/authorizations/<authorization_id>")
    @bp.get("/<authorization_id>")
    def get_authorization(authorization_id: str):
        resolved = _resolve_service()
        record = resolved.get_authorization(authorization_id)
        if not record:
            return jsonify(
                {"error": f"Authorization '{authorization_id}' not found"}
            ), 404
        return jsonify(record), 200

    @bp.get("/authorizations")
    @bp.get("")
    def list_authorizations():
        resolved = _resolve_service()
        return jsonify({"authorizations": resolved.list_authorizations()}), 200

    @bp.get("/outbox")
    def list_outbox():
        resolved = _resolve_service()
        return jsonify({"outbox": resolved.list_outbox()}), 200

    @bp.get("/reviews/<request_id>")
    def get_review_status(request_id: str):
        resolved = _resolve_service(lookup_key=f"req:{request_id}")
        review_request = resolved.get_human_review_request(request_id)
        if not review_request:
            return jsonify(
                {"error": f"Human review request '{request_id}' not found"}
            ), 404
        result: dict[str, Any] = {
            "request_id": request_id,
            "status": review_request["status"],
            "patient_id": review_request["patient_id"],
            "procedure_code": review_request["procedure_code"],
            "reason": review_request["reason"],
        }
        if review_request["status"] == "COMPLETED" and review_request["review_id"]:
            result["review"] = resolved.get_human_review_by_id(
                review_request["review_id"]
            )
        return jsonify(result), 200

    @bp.route("/physician-review/<approval_token>", methods=["GET", "POST"])
    def physician_review_form(approval_token: str):
        """Minimal same-origin approval page for the physician's opaque link."""
        token_hash = hashlib.sha256(approval_token.encode("utf-8")).hexdigest()
        resolved = _resolve_service(lookup_key=f"tok:{token_hash}")
        review_request = resolved.get_human_review_request_by_approval_token(
            approval_token
        )
        if not review_request:
            return render_template_string("<h1>Review link is invalid.</h1>"), 404
        if request.method == "POST":
            try:
                principal = authenticated_review_principal()
            except PermissionError as error:
                return jsonify({"error": str(error)}), 403
            reviewer_id = request.form.get("reviewer_id", "").strip()
            reviewer_type = request.form.get("reviewer_type", "").strip()
            disposition = request.form.get("disposition", "").strip().upper()
            clinical_notes = request.form.get("clinical_notes", "").strip()
            if not all([reviewer_id, reviewer_type, disposition]):
                return render_template_string(
                    "<h1>Reviewer identity and disposition are required.</h1>"
                ), 400
            try:
                resolved.complete_human_review_request(
                    review_request["request_id"],
                    patient_id=review_request["patient_id"],
                    procedure_code=review_request["procedure_code"],
                    reviewer_id=reviewer_id,
                    reviewer_type=reviewer_type,
                    disposition=disposition,
                    clinical_notes=clinical_notes,
                    authenticated_principal=principal,
                )
            except (ValueError, PermissionError) as exc:
                return render_template_string(
                    "<h1>Review could not be submitted.</h1><p>{{ error }}</p>",
                    error=str(exc),
                ), 409
            return render_template_string(
                "<h1>Review submitted</h1><p>The authorization workflow may now continue.</p>"
            )
        if review_request["status"] != "PENDING":
            return render_template_string(
                "<h1>This review is already {{ status }}.</h1>",
                status=review_request["status"],
            ), 409
        ns_query = (
            f"?namespace={resolved.namespace}"
            if resolved.namespace != "default"
            else ""
        )
        return render_template_string(
            """<!doctype html><title>Physician Review</title>
            <h1>Physician Review</h1><p>Request {{ request_id }}</p>
            <form method="post" action="/healthcare/physician-review/{{ approval_token }}/resume{{ ns_query }}"><label>Reviewer ID <input name="reviewer_id" required></label><br>
            <label>Reviewer type <input name="reviewer_type" value="LICENSED_PHYSICIAN" required></label><br>
            <label>Disposition <select name="disposition"><option value="DENY">Deny</option><option value="APPROVE">Approve</option><option value="SKIP_REVIEW">Skip review</option></select></label><br>
            <label>Clinical rationale<br><textarea name="clinical_notes" required rows="5" cols="60"></textarea></label><br>
            <button type="submit">Submit review</button></form>""",
            request_id=review_request["request_id"],
            approval_token=approval_token,
            ns_query=ns_query,
        )

    @bp.post("/reviews")
    def record_review():
        try:
            principal = authenticated_review_principal()
        except PermissionError as error:
            return jsonify({"error": str(error)}), 403
        payload = request.get_json(force=True) or {}
        if not isinstance(payload, dict) or "authenticated_principal" in payload:
            return jsonify({"error": "Invalid review payload"}), 400
        if principal:
            payload["authenticated_principal"] = principal
            if not payload.get("request_id"):
                return jsonify({"error": "A pending review request is required"}), 400
        required = [
            "patient_id",
            "procedure_code",
            "reviewer_id",
            "reviewer_type",
            "disposition",
        ]
        missing = [f for f in required if f not in payload]
        if missing:
            return jsonify(
                {"error": f"Missing required fields: {', '.join(missing)}"}
            ), 400

        req_id = payload.get("request_id")
        resolved = _resolve_service(lookup_key=f"req:{req_id}" if req_id else None)
        if req_id:
            try:
                completed = resolved.complete_human_review_request(**payload)
            except PermissionError as exc:
                return jsonify({"error": str(exc)}), 403
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 409
            return jsonify({"status": "recorded", **completed}), 200 if completed[
                "idempotent"
            ] else 201
        review = resolved.record_human_review(
            patient_id=payload["patient_id"],
            procedure_code=payload["procedure_code"],
            reviewer_id=payload["reviewer_id"],
            reviewer_type=payload["reviewer_type"],
            disposition=payload["disposition"],
            clinical_notes=payload.get("clinical_notes", ""),
            review_id=payload.get("review_id"),
        )
        return jsonify({"status": "recorded", "review": review}), 201

    return bp


def create_healthcare_state_blueprint(
    service: AuthorizationStateService | None = None,
) -> Blueprint:
    """Convenience factory providing the /healthcare prefix."""
    return create_authorization_state_blueprint(
        service=service, url_prefix="/healthcare", name="healthcare_state"
    )


def authenticated_review_principal():
    if os.environ.get("PHYSICIAN_REVIEW_MODE", "auto").lower() != "external":
        return None
    from core.action_authority import authenticate_action

    return authenticate_action(
        request.headers.get("Authorization"), "human.review.complete"
    )
