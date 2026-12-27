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
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (domain, namespace)
                )
                """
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
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO fault_profiles (domain, namespace, profile, stale_snapshot, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(domain, namespace) DO UPDATE SET
                    profile = excluded.profile,
                    stale_snapshot = excluded.stale_snapshot,
                    updated_at = excluded.updated_at
                """,
                (domain, ns, clean_profile, stale_json, now_iso),
            )
        return clean_profile

    def reset(self, domain: str, namespace: str | None = None) -> None:
        ns = self._norm_namespace(namespace)
        now_iso = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO fault_profiles (domain, namespace, profile, stale_snapshot, updated_at)
                VALUES (?, ?, 'none', NULL, ?)
                ON CONFLICT(domain, namespace) DO UPDATE SET
                    profile = 'none',
                    stale_snapshot = NULL,
                    updated_at = excluded.updated_at
                """,
                (domain, ns, now_iso),
            )
