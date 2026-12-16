"""The incident ledger: hard numbers in SQL, meaning in Meko.

Meko holds what the agents saw, said and learned. The ledger holds the rows an
SRE lead wants to query: one row per incident (time to mitigate, agent steps,
tokens) and one row per decision, each pointing at the Meko conversation and
message that explains it.

DATABASE_URL=postgresql://... uses Postgres (psycopg 3). YugabyteDB's YSQL API
speaks the Postgres protocol, so the same URL format points at it.
Without DATABASE_URL a local SQLite file (.incident-trail/ledger.db) is used.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS incidents (
        incident_id TEXT PRIMARY KEY,
        service TEXT NOT NULL,
        title TEXT NOT NULL,
        datapack_id TEXT NOT NULL,
        reasoner TEXT NOT NULL,
        known_pattern TEXT,
        agent_steps INTEGER NOT NULL,
        context_tokens INTEGER NOT NULL,
        baseline_tokens INTEGER NOT NULL,
        minutes_to_mitigate INTEGER NOT NULL,
        approved_by TEXT,
        status TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS decisions (
        incident_id TEXT NOT NULL,
        seq INTEGER NOT NULL,
        agent TEXT NOT NULL,
        step TEXT NOT NULL,
        summary TEXT NOT NULL,
        meko_conversation_id TEXT NOT NULL,
        meko_message_id TEXT NOT NULL,
        cites TEXT NOT NULL,
        evidence TEXT NOT NULL,
        tokens_sent INTEGER NOT NULL,
        PRIMARY KEY (incident_id, seq)
    )""",
]


class Ledger:
    def __init__(self, url: str | None = None, home: Path | None = None):
        url = url if url is not None else os.environ.get("DATABASE_URL", "")
        if url.startswith(("postgres://", "postgresql://")):
            import psycopg  # optional dependency: pip install "psycopg[binary]"

            self.conn = psycopg.connect(url, autocommit=True)
            self.kind, self.ph = "postgres", "%s"
        else:
            home = home or Path(".incident-trail")
            home.mkdir(exist_ok=True)
            self.conn = sqlite3.connect(home / "ledger.db", isolation_level=None)
            self.kind, self.ph = "sqlite", "?"
        for stmt in SCHEMA:
            self.conn.execute(stmt)

    def _q(self, sql: str) -> str:
        return sql.replace("?", self.ph)

    def execute(self, sql: str, params: tuple = ()) -> list[tuple]:
        cur = self.conn.execute(self._q(sql), params)
        try:
            return list(cur.fetchall())
        except Exception:  # noqa: BLE001  (no result set)
            return []

    def reset(self) -> None:
        self.execute("DELETE FROM decisions")
        self.execute("DELETE FROM incidents")

    def add_decision(self, row: dict) -> None:
        cols = list(row)
        self.execute(
            f"INSERT INTO decisions ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
            tuple(row[c] for c in cols),
        )

    def add_incident(self, row: dict) -> None:
        cols = list(row)
        self.execute(f"DELETE FROM incidents WHERE incident_id = ?", (row["incident_id"],))
        self.execute(
            f"INSERT INTO incidents ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
            tuple(row[c] for c in cols),
        )

    def has_incident(self, incident_id: str) -> bool:
        return bool(self.execute("SELECT 1 FROM incidents WHERE incident_id = ?", (incident_id,)))

    def report(self) -> list[tuple]:
        return self.execute(
            """SELECT incident_id, service, agent_steps, minutes_to_mitigate, context_tokens,
                      baseline_tokens, known_pattern IS NOT NULL, approved_by
               FROM incidents ORDER BY incident_id"""
        )
