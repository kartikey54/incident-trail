# Runbook: database connection pool exhaustion

Owner: platform-sre. Applies to every service that talks to Postgres through a client-side pool.

## Symptoms
- HTTP 5xx or 503 from the service while the database itself looks healthy (CPU under 50 percent, no lock waits).
- Log lines like `timeout acquiring connection from pool` or `Connection is not available, request timed out`.
- Pool wait time p99 climbs into seconds. Active connections sit at the pool maximum.

## Likely causes
1. A deploy or config change lowered the pool size (DB_POOL_MAX, maximumPoolSize, pool_size).
2. A slow query holds connections longer than usual.
3. A connection leak in new code (connections are borrowed and never returned).

## Checks
- Compare the pool maximum in the running config with the previous release.
- Check pool wait time and active connections against the deploy timeline.
- Check database CPU and slow query log to rule out cause 2.

## Mitigation
- If a deploy in the last 30 minutes changed the pool size, roll back that deploy first. Do not raise the pool size by hand during an incident: it hides the real change and drifts from git.
- If no deploy changed the pool, restart the pods to drop leaked connections, then look for a leak.

## Verify
- 5xx rate under 0.5 percent for 10 minutes and pool wait p99 under 50 ms.
