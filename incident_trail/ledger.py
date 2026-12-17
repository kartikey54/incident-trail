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
        cause_type TEXT,
        truth_cause TEXT,
        wall_seconds REAL,
        PRIMARY KEY (arm, incident_id)
    )""",
    # one row per approved lesson: where it came from and what it is about (truth_cause is for scoring only)
    """CREATE TABLE IF NOT EXISTS it_lessons (
        arm TEXT NOT NULL,
        lesson_id TEXT NOT NULL,
        source_incident TEXT NOT NULL,
        cause_type TEXT,
        guardrail INTEGER NOT NULL,
        origin TEXT NOT NULL,
        PRIMARY KEY (arm, lesson_id)
    )""",
    # one row per lesson check triage made: accepted or rejected, and why
    """CREATE TABLE IF NOT EXISTS it_lesson_checks (
        arm TEXT NOT NULL,
        incident_id TEXT NOT NULL,
        lesson_id TEXT NOT NULL,
        accepted INTEGER NOT NULL,
        reason TEXT NOT NULL,
        PRIMARY KEY (arm, incident_id, lesson_id)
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

# Columns added after the first release; older ledgers get them on start.
MIGRATIONS = ["ALTER TABLE it_incidents ADD COLUMN cause_type TEXT", "ALTER TABLE it_incidents ADD COLUMN truth_cause TEXT",
              "ALTER TABLE it_incidents ADD COLUMN wall_seconds REAL"]

# Was each lesson check right? A pattern lesson should be accepted exactly when the incident has the same
# cause as the incident it came from; a guardrail should never be accepted.
LESSON_SCORE_SQL = """SELECT c.incident_id, c.lesson_id, c.accepted,
       CASE WHEN l.guardrail = 0 AND l.cause_type = i.truth_cause THEN 1 ELSE 0 END AS should_accept, c.reason
FROM it_lesson_checks c
JOIN it_lessons l ON l.arm = c.arm AND l.lesson_id = c.lesson_id
JOIN it_incidents i ON i.arm = c.arm AND i.incident_id = c.incident_id
WHERE c.arm = ?
ORDER BY c.incident_id, c.lesson_id"""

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
    def __del__(self) -> None:  # close the connection when the workspace goes away (no ResourceWarning)
        try:
            self.conn.close()
        except Exception:  # noqa: BLE001
            pass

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
        for stmt in MIGRATIONS:
            try:
                self.conn.execute(stmt)
            except Exception:  # noqa: BLE001  (the column is already there)
                pass

    def _q(self, sql: str) -> str:
        return sql.replace("?", self.ph)

    def execute(self, sql: str, params: tuple = ()) -> list[tuple]:
        cur = self.conn.execute(self._q(sql), params)
        try:
            return list(cur.fetchall())
        except Exception:  # noqa: BLE001  (no result set)
            return []

    def reset(self) -> None:
        self.execute("DELETE FROM it_lesson_checks WHERE arm = ?", (self.arm,))
        self.execute("DELETE FROM it_lessons WHERE arm = ?", (self.arm,))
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

    def add_lesson(self, lesson_id: str, source_incident: str, cause_type: str | None, guardrail: bool, origin: str) -> None:
        self.execute("DELETE FROM it_lessons WHERE arm = ? AND lesson_id = ?", (self.arm, lesson_id))
        self.execute("INSERT INTO it_lessons (arm, lesson_id, source_incident, cause_type, guardrail, origin) "
                     "VALUES (?, ?, ?, ?, ?, ?)", (self.arm, lesson_id, source_incident, cause_type, int(guardrail), origin))

    def add_lesson_check(self, incident_id: str, lesson_id: str, accepted: bool, reason: str) -> None:
        self.execute("DELETE FROM it_lesson_checks WHERE arm = ? AND incident_id = ? AND lesson_id = ?",
                     (self.arm, incident_id, lesson_id))
        self.execute("INSERT INTO it_lesson_checks (arm, incident_id, lesson_id, accepted, reason) VALUES (?, ?, ?, ?, ?)",
                     (self.arm, incident_id, lesson_id, int(accepted), reason[:500]))

    def lesson_scores(self) -> dict:
        """Check-level confusion matrix plus incident-level outcomes, from SQL alone."""
        rows = self.execute(LESSON_SCORE_SQL, (self.arm,))
        m = {"correct_accepts": 0, "correct_rejects": 0, "wrong_accepts": 0, "missed_accepts": 0}
        for _, _, acc, should, _ in rows:
            key = ("correct_accepts" if should else "wrong_accepts") if acc else ("missed_accepts" if should else "correct_rejects")
            m[key] += 1
        lessons = self.execute("SELECT lesson_id, source_incident, cause_type, guardrail FROM it_lessons WHERE arm = ?", (self.arm,))
        out = []
        for inc, known, truth, cause in self.execute(
                "SELECT incident_id, known_pattern, truth_cause, cause_type FROM it_incidents WHERE arm = ? ORDER BY incident_id",
                (self.arm,)):
            avail = any(src < inc and c == truth and not g for _, src, c, g in lessons)
            used = next((c for lid, _, c, g in lessons if known and known.endswith(lid)), None) if known else None
            outcome = ("correct reuse" if used == truth else "wrong reuse") if known else (
                "missed reuse" if avail else "correctly not reused")
            out.append({"incident": inc, "outcome": outcome, "lesson_available": avail, "diagnosis_correct": cause == truth})
        m["incidents"] = out
        m["checks"] = len(rows)
        return m

    def has_incident(self, incident_id: str) -> bool:
        return bool(self.execute("SELECT 1 FROM it_incidents WHERE arm = ? AND incident_id = ?", (self.arm, incident_id)))

    def report(self) -> list[tuple]:
        return self.execute(
            """SELECT incident_id, service, agent_steps, minutes_to_mitigate, model_tokens_in, model_tokens_out,
                      known_pattern, lessons_rejected, tokens_measured, model, fallbacks, model_calls, wall_seconds
               FROM it_incidents WHERE arm = ? ORDER BY incident_id""", (self.arm,))

    def audit(self) -> list[tuple]:
        return self.execute(AUDIT_SQL, (self.arm,))


def ledger_markdown(led: Ledger) -> str:
    """A SQL-derived summary for Meko's knowledge base. Diagnosed causes only (never the scoring labels)."""
    rows = led.execute("""SELECT incident_id, service, COALESCE(cause_type, 'other'), status, minutes_to_mitigate,
                                 model_tokens_in, known_pattern, approved_by
                          FROM it_incidents WHERE arm = ? ORDER BY incident_id""", (led.arm,))
    by: dict[str, list] = {}
    for r in rows:
        by.setdefault(r[2], []).append(r)
    lines = ["# Incident ledger", "",
             f"Generated from the SQL incident ledger ({led.kind}) after every incident. One section per diagnosed cause.", ""]
    for cause, rs in sorted(by.items()):
        reused = [r for r in rs if r[6]]
        mins = sum(r[4] for r in rs) / len(rs)
        toks = sum(r[5] for r in rs) / len(rs)
        lines += [f"## {cause}: {len(rs)} incident{'s' if len(rs) != 1 else ''}, a lesson reused in {len(reused)} of {len(rs)}, "
                  f"mean {mins:.0f} illustrative minutes and {toks:,.0f} model input tokens", "",
                  f"Incidents: {', '.join(f'{r[0]} ({r[1]})' for r in rs)}."
                  + (f" Reused a lesson: {', '.join(r[0] for r in reused)}." if reused else ""), ""]
        for r in rs:
            lines.append(f"- {r[0]} {r[1]}: {r[3]}, {r[4]} illustrative minutes, {r[5]:,} model input tokens, "
                         f"lesson reused: {r[6] or 'none'}, approved by: {r[7] or 'nobody (escalated)'}.")
        lines.append("")
    return "\n".join(lines)
