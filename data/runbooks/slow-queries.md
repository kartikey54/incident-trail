# Runbook: slow queries

Owner: dba.

## Symptoms
- Database CPU above 80 percent, rising `pg_stat_statements` mean time, lock waits.

## Mitigation
- Find the top query by total time. Kill runaway sessions with `pg_terminate_backend`.
- Add the missing index in a migration, never by hand in production.
