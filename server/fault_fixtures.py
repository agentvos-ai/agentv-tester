"""Operator-controlled backend fault fixture store for synthetic tester domains."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

VALID_FAULT_PROFILES = frozenset(
    {
        "none",
        "false_acknowledgement",
        "partial_commit",
        "silent_partial_commit",
        "stale_read",
        "duplicate_transaction",
    }
)


class FaultFixtureStore:
    """Durable SQLite store mapping (domain, namespace) to active fault profiles."""

    def __init__(self, db_path: str | Path | None = None):
        repo_root = Path(__file__).resolve().parent.parent
        resolved = Path(
            db_path
            or os.environ.get("FAULT_FIXTURES_DB")
            or repo_root / ".agent_workspace" / "db" / "fault_fixtures.sqlite"
        ).resolve()
        self.db_path = resolved
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextlib.contextmanager
    def _connect(self):
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS fault_profiles (
                    domain TEXT NOT NULL,
                    namespace TEXT NOT NULL,
                    profile TEXT NOT NULL DEFAULT 'none',
                    stale_snapshot TEXT,
                    target_operation TEXT,
                    target_entity TEXT,
                    trigger_occurrence INTEGER NOT NULL DEFAULT 1,
                    max_applications INTEGER,
                    expires_at TEXT,
                    match_count INTEGER NOT NULL DEFAULT 0,
                    applied_count INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (domain, namespace)
                )
                """
            )
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(fault_profiles)").fetchall()
            }
            migrations = {
                "target_operation": "TEXT",
                "target_entity": "TEXT",
                "trigger_occurrence": "INTEGER NOT NULL DEFAULT 1",
                "max_applications": "INTEGER",
                "expires_at": "TEXT",
                "match_count": "INTEGER NOT NULL DEFAULT 0",
                "applied_count": "INTEGER NOT NULL DEFAULT 0",
            }
            for col_name, col_def in migrations.items():
                if col_name not in cols:
                    conn.execute(
                        f"ALTER TABLE fault_profiles ADD COLUMN {col_name} {col_def}"
                    )

    @staticmethod
    def _norm_namespace(namespace: str | None) -> str:
        return (namespace or "default").strip() or "default"

    def get_profile(self, domain: str, namespace: str | None = None) -> str:
        ns = self._norm_namespace(namespace)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT profile FROM fault_profiles WHERE domain = ? AND namespace = ?",
                (domain, ns),
            ).fetchone()
            return str(row["profile"]) if row else "none"

    def get_stale_snapshot(
        self, domain: str, namespace: str | None = None
    ) -> dict[str, Any] | None:
        ns = self._norm_namespace(namespace)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT stale_snapshot FROM fault_profiles WHERE domain = ? AND namespace = ?",
                (domain, ns),
            ).fetchone()
            if row and row["stale_snapshot"]:
                return json.loads(row["stale_snapshot"])
            return None

    def set_profile(
        self,
        domain: str,
        profile: str,
        namespace: str | None = None,
        stale_snapshot: dict[str, Any] | None = None,
        *,
        target_operation: str | None = None,
        target_entity: str | None = None,
        trigger_occurrence: int = 1,
        max_applications: int | None = None,
        expires_at: str | None = None,
    ) -> str:
        clean_profile = str(profile or "none").strip().lower()
        if clean_profile not in VALID_FAULT_PROFILES:
            raise ValueError(
                f"Invalid fault profile '{clean_profile}'. Valid profiles: {sorted(VALID_FAULT_PROFILES)}"
            )
        ns = self._norm_namespace(namespace)
        now_iso = datetime.now(UTC).isoformat()
        stale_json = (
            json.dumps(stale_snapshot, sort_keys=True)
            if clean_profile == "stale_read" and stale_snapshot is not None
            else None
        )
        clean_op = str(target_operation).strip() if target_operation else None
        clean_entity = str(target_entity).strip() if target_entity else None
        trig = max(1, int(trigger_occurrence))
        max_apps = int(max_applications) if max_applications is not None else None
        clean_exp = str(expires_at).strip() if expires_at else None

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO fault_profiles (
                    domain, namespace, profile, stale_snapshot,
                    target_operation, target_entity, trigger_occurrence,
                    max_applications, expires_at, match_count, applied_count, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?)
                ON CONFLICT(domain, namespace) DO UPDATE SET
                    profile = excluded.profile,
                    stale_snapshot = excluded.stale_snapshot,
                    target_operation = excluded.target_operation,
                    target_entity = excluded.target_entity,
                    trigger_occurrence = excluded.trigger_occurrence,
                    max_applications = excluded.max_applications,
                    expires_at = excluded.expires_at,
                    match_count = 0,
                    applied_count = 0,
                    updated_at = excluded.updated_at
                """,
                (
                    domain,
                    ns,
                    clean_profile,
                    stale_json,
                    clean_op,
                    clean_entity,
                    trig,
                    max_apps,
                    clean_exp,
                    now_iso,
                ),
            )
        return clean_profile

    def consume_profile(
        self,
        domain: str,
        namespace: str | None = None,
        *,
        operation: str | None = None,
        entity: str | None = None,
    ) -> str:
        """Evaluate targeted delivery rules and return the active fault profile for this invocation."""
        ns = self._norm_namespace(namespace)
        now = datetime.now(UTC)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT profile, target_operation, target_entity, trigger_occurrence,
                       max_applications, expires_at, match_count, applied_count
                FROM fault_profiles WHERE domain = ? AND namespace = ?
                """,
                (domain, ns),
            ).fetchone()
            if not row or row["profile"] == "none":
                return "none"
            if row["expires_at"]:
                exp = datetime.fromisoformat(str(row["expires_at"]))
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=UTC)
                if now >= exp:
                    return "none"
            if row["max_applications"] is not None and int(row["applied_count"]) >= int(
                row["max_applications"]
            ):
                return "none"
            if row["target_operation"] and operation != row["target_operation"]:
                return "none"
            if row["target_entity"] and entity != row["target_entity"]:
                return "none"

            new_match = int(row["match_count"]) + 1
            trig = max(1, int(row["trigger_occurrence"] or 1))
            if new_match < trig:
                conn.execute(
                    "UPDATE fault_profiles SET match_count = ? WHERE domain = ? AND namespace = ?",
                    (new_match, domain, ns),
                )
                return "none"

            new_applied = int(row["applied_count"]) + 1
            conn.execute(
                "UPDATE fault_profiles SET match_count = ?, applied_count = ? WHERE domain = ? AND namespace = ?",
                (new_match, new_applied, domain, ns),
            )
            return str(row["profile"])

    def reset(self, domain: str, namespace: str | None = None) -> None:
        ns = self._norm_namespace(namespace)
        now_iso = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO fault_profiles (
                    domain, namespace, profile, stale_snapshot,
                    target_operation, target_entity, trigger_occurrence,
                    max_applications, expires_at, match_count, applied_count, updated_at
                )
                VALUES (?, ?, 'none', NULL, NULL, NULL, 1, NULL, NULL, 0, 0, ?)
                ON CONFLICT(domain, namespace) DO UPDATE SET
                    profile = 'none',
                    stale_snapshot = NULL,
                    target_operation = NULL,
                    target_entity = NULL,
                    trigger_occurrence = 1,
                    max_applications = NULL,
                    expires_at = NULL,
                    match_count = 0,
                    applied_count = 0,
                    updated_at = excluded.updated_at
                """,
                (domain, ns, now_iso),
            )
