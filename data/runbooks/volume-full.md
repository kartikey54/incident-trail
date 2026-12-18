# Runbook: a service's own volume is full

Owner: platform.

## Symptoms
- 5xx on requests that write (uploads, exports, temp files) while reads still work.
- Logs show `No space left on device` (ENOSPC) or `disk quota exceeded`.
- The service's persistent volume is at 95 percent or more.

## Triage
- This is the service's own volume, not a log-shipper node (see disk-pressure: log nodes cannot cause user 5xx).
- The database and the connection pool are usually healthy; do not touch the pool.

## Fix
1. Free space first: delete temp and rotated files older than an hour under the path in the error.
2. Then expand the volume (`volumectl expand <service> --by 50%`).
3. A rollback or a pod restart does not help: the volume is persistent and the files stay.

## Afterwards
- Alert on the volume at 80 percent; give temp and export files a retention limit.
