# Runbook: slow queries and lock contention

Owner: dba.

## Symptoms
- `db_cpu_high` alert: database CPU above 80 percent, rising `pg_stat_statements` mean time, lock waits.
- Services that use the database see connection pool timeouts too, because every connection waits behind the slow work. The pool is a victim here, not the cause.

## Triage
- `db_cpu_high` is user-facing when lock waits climb: treat it as related to API 5xx.
- Look at `pg_stat_activity` for one session that has run for minutes and holds locks (often a batch job).

## Mitigation
- Terminate the runaway session with `SELECT pg_terminate_backend(<pid>)`. This needs on-call approval.
- Do not raise the pool size: more connections pile more work onto a saturated database.
- A rollback does not help unless a recent deploy started the slow query.
- Add the missing index in a migration, never by hand in production.
