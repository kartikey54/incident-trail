"""The incident ledger: hard numbers in SQL, meaning in Meko.

Meko holds what the agents saw, said and learned. The ledger holds the rows an
SRE lead wants to query: one row per incident (time to mitigate, agent steps,
model tokens, which lesson was reused) and one row per decision, each pointing
at the Meko conversation and message that explains it.

DATABASE_URL=postgresql://... uses Postgres through psycopg 3. The recorded
demo runs it on YugabyteDB (YSQL, port 5433), which speaks the Postgres wire
protocol. Without DATABASE_URL a local SQLite file (.incident-trail/ledger.db)
is used.

`arm` separates runs that share one database: the main demo is "main"; the A/B
benchmark writes "memory" and "control".
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS it_incidents (
        arm TEXT NOT NULL,
        incident_id TEXT NOT NULL,
        service TEXT NOT NULL,
        title TEXT NOT NULL,
        datapack_id TEXT NOT NULL,
        reasoner TEXT NOT NULL,
        model TEXT NOT NULL,
        known_pattern TEXT,
        lessons_rejected INTEGER NOT NULL,
        agent_steps INTEGER NOT NULL,
        model_calls INTEGER NOT NULL,
        model_tokens_in INTEGER NOT NULL,
        model_tokens_out INTEGER NOT NULL,
        tokens_measured INTEGER NOT NULL,
        fallbacks INTEGER NOT NULL,
        minutes_to_mitigate INTEGER NOT NULL,
        approved_by TEXT,
        status TEXT NOT NULL,
        PRIMARY KEY (arm, incident_id)
    )""",
    """CREATE TABLE IF NOT EXISTS it_decisions (
        arm TEXT NOT NULL,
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
        model_tokens_in INTEGER NOT NULL,
        PRIMARY KEY (arm, incident_id, seq)
    )""",
    # Views keep the short names for ad-hoc SQL.
    "CREATE VIEW IF NOT EXISTS incidents AS SELECT * FROM it_incidents",
    "CREATE VIEW IF NOT EXISTS decisions AS SELECT * FROM it_decisions",
]

# The audit question an SRE lead asks: which production changes did a human approve,
# what did they cost, and which Meko message explains each one?
AUDIT_SQL = """SELECT i.incident_id, i.service, a.summary AS approval, i.minutes_to_mitigate AS sim_min,
       i.model_tokens_in AS tokens_in, COALESCE(i.known_pattern, '-') AS reused_lesson,
       p.summary AS plan, p.meko_message_id AS plan_message, a.meko_message_id AS approval_message
FROM it_incidents i
JOIN it_decisions a ON a.arm = i.arm AND a.incident_id = i.incident_id AND a.step = 'approval'
JOIN it_decisions p ON p.arm = i.arm AND p.incident_id = i.incident_id AND p.step = 'plan'
WHERE i.arm = ?
ORDER BY i.incident_id"""


class Ledger:
    def __init__(self, url: str | None = None, home: Path | None = None, arm: str = "main"):
        url = url if url is not None else os.environ.get("DATABASE_URL", "")
        self.arm = arm
        self.server = ""
        if url.startswith(("postgres://", "postgresql://")):
            try:
                import psycopg  # optional dependency: pip install "psycopg[binary]"
            except ImportError as exc:
                raise RuntimeError('DATABASE_URL is set but psycopg is missing: pip install "psycopg[binary]"') from exc
            try:
                self.conn = psycopg.connect(url, autocommit=True, connect_timeout=10)
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError(f"Cannot connect to the Postgres ledger at DATABASE_URL: {str(exc).strip()[:160]}") from exc
            self.kind, self.ph = "postgres", "%s"
            ver = self.conn.execute("SELECT version()").fetchone()[0]
            self.server = ver.split(" on ")[0]
            if "-YB-" in ver:
                self.kind = "yugabytedb"
            schema = [s.replace("CREATE VIEW IF NOT EXISTS", "CREATE OR REPLACE VIEW") for s in SCHEMA]
        else:
            home = home or Path(".incident-trail")
            home.mkdir(exist_ok=True)
            self.conn = sqlite3.connect(home / "ledger.db", isolation_level=None)
            self.kind, self.ph, self.server = "sqlite", "?", f"SQLite {sqlite3.sqlite_version}"
            schema = SCHEMA
        for stmt in schema:
            try:
                self.conn.execute(stmt)
            except Exception:  # noqa: BLE001  (an old table or view with the same name)
                if "VIEW" not in stmt:
                    raise

    def _q(self, sql: str) -> str:
        return sql.replace("?", self.ph)

    def execute(self, sql: str, params: tuple = ()) -> list[tuple]:
        cur = self.conn.execute(self._q(sql), params)
        try:
            return list(cur.fetchall())
        except Exception:  # noqa: BLE001  (no result set)
            return []

    def reset(self) -> None:
        self.execute("DELETE FROM it_decisions WHERE arm = ?", (self.arm,))
        self.execute("DELETE FROM it_incidents WHERE arm = ?", (self.arm,))

    def add_decision(self, row: dict) -> None:
        row = dict(row, arm=self.arm)
        cols = list(row)
        self.execute(
            f"INSERT INTO it_decisions ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
            tuple(row[c] for c in cols),
        )

    def add_incident(self, row: dict) -> None:
        row = dict(row, arm=self.arm)
        cols = list(row)
        self.execute("DELETE FROM it_incidents WHERE arm = ? AND incident_id = ?", (self.arm, row["incident_id"]))
        self.execute(
            f"INSERT INTO it_incidents ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
            tuple(row[c] for c in cols),
        )

    def has_incident(self, incident_id: str) -> bool:
        return bool(self.execute("SELECT 1 FROM it_incidents WHERE arm = ? AND incident_id = ?", (self.arm, incident_id)))

    def report(self) -> list[tuple]:
        return self.execute(
            """SELECT incident_id, service, agent_steps, minutes_to_mitigate, model_tokens_in, model_tokens_out,
                      known_pattern, lessons_rejected, tokens_measured, model, fallbacks
               FROM it_incidents WHERE arm = ? ORDER BY incident_id""", (self.arm,))

    def audit(self) -> list[tuple]:
        return self.execute(AUDIT_SQL, (self.arm,))
